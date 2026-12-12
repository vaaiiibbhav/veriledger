"""Random settlement files against random payments (ADR-0008).

For every batch, whatever the file holds:
- the bank account's movement in the ledger, from the matched payments and their fees,
  equals the file's net total for the matched lines;
- each line that names its payment ends as the matching rules say it should.

Everything commits for real; each example opens its own bank account.

Budget: VERILEDGER_PROPERTY_PROFILE=ci runs 200 examples; the default is a quick run.
"""

import os
from dataclasses import dataclass
from random import Random
from uuid import uuid4

from hypothesis import given, settings
from hypothesis import strategies as st
from ledger_sql import Payment
from settlement_sql import Row, awaiting, india_today, open_bank, settlement_file
from sqlalchemy import Engine, text

from veriledger.ledger.service import domain_errors
from veriledger.reconciliation.service import import_batch, reconcile

EXAMPLES = {"dev": 15, "ci": 200}[os.environ.get("VERILEDGER_PROPERTY_PROFILE", "dev")]
TOLERANCE = 500


@dataclass(frozen=True)
class Plan:
    """A payment, and what the bank's file says about it."""

    direction: str
    amount: int
    fate: str  # exact, fee, favour (we got more), over (fee above tolerance), twice, absent
    delta: int


def line_amount(plan: Plan) -> int:
    cost = {"fee": plan.delta, "over": TOLERANCE + plan.delta, "favour": -plan.delta}
    signed = cost.get(plan.fate, 0)  # what the difference costs us
    return plan.amount - signed if plan.direction == "IN" else plan.amount + signed


plans = st.lists(
    st.builds(
        Plan,
        direction=st.sampled_from(["IN", "OUT"]),
        amount=st.integers(2_000, 1_000_000),
        fate=st.sampled_from(["exact", "fee", "favour", "over", "twice", "absent"]),
        delta=st.integers(1, TOLERANCE),
    ),
    max_size=8,
)
# Lines naming no payment; their amounts often repeat, to make ambiguous pairs.
extras = st.lists(
    st.tuples(st.sampled_from(["IN", "OUT"]), st.sampled_from([2_000, 2_001, 50_000])),
    max_size=4,
)

AGREEMENT = text(
    "WITH matched AS ("
    " SELECT m.payment_id, m.fee_entry_id, l.direction, l.amount_minor"
    " FROM settlement_match m JOIN settlement_line l ON l.id = m.settlement_line_id"
    " WHERE l.batch_id = :batch) "
    "SELECT"
    " (SELECT coalesce(sum(CASE direction WHEN 'IN' THEN amount_minor ELSE -amount_minor END), 0)"
    "  FROM matched) AS bank_says,"
    " (SELECT coalesce(sum(CASE jl.direction WHEN 'DEBIT' THEN jl.amount_minor"
    "   ELSE -jl.amount_minor END), 0)"
    "  FROM journal_line jl JOIN journal_entry e ON e.id = jl.entry_id"
    "  WHERE jl.account_id = :account AND ("
    "   (e.transaction_id IN (SELECT payment_id FROM matched) AND e.reverses_entry_id IS NULL)"
    "   OR e.id IN (SELECT fee_entry_id FROM matched))) AS ledger_says"
)
OUTCOMES = text(
    "SELECT l.our_reference, 'MATCH:' || m.method || ':' || m.fee_minor AS outcome "
    "FROM settlement_match m JOIN settlement_line l ON l.id = m.settlement_line_id "
    "WHERE l.batch_id = :batch AND l.our_reference IS NOT NULL "
    "UNION ALL SELECT l.our_reference, x.kind::text FROM reconciliation_exception x "
    "JOIN settlement_line l ON l.id = x.settlement_line_id "
    "WHERE x.batch_id = :batch AND l.our_reference IS NOT NULL"
)


def expected(plan: Plan) -> list[str]:
    return {
        "exact": ["MATCH:EXACT:0"],
        "fee": [f"MATCH:FEE:{plan.delta}"],
        "favour": ["AMOUNT_MISMATCH"],
        "over": ["AMOUNT_MISMATCH"],
        "twice": ["DUPLICATE_SETTLEMENT", "MATCH:EXACT:0"],
        "absent": [],
    }[plan.fate]


@settings(max_examples=EXAMPLES, deadline=None)
@given(plans=plans, extras=extras, order=st.randoms(use_true_random=False))
def test_matched_lines_agree_with_the_ledger(
    admin_engine: Engine,
    app_engine: Engine,
    plans: list[Plan],
    extras: list[tuple[str, int]],
    order: Random,
) -> None:
    with admin_engine.begin() as conn:
        bank = open_bank(conn, tolerance=TOLERANCE)
    payments: list[tuple[Plan, Payment]] = []
    with app_engine.begin() as conn:
        for plan in plans:
            payments.append((plan, awaiting(conn, bank, plan.direction, plan.amount)))
        today = india_today(conn)

    rows = [Row(f"x-{n}", d, amount) for n, (d, amount) in enumerate(extras)]
    for n, (plan, payment) in enumerate(payments):
        copies = {"twice": 2, "absent": 0}.get(plan.fate, 1)
        rows += [
            Row(f"p-{n}-{k}", plan.direction, line_amount(plan), str(payment.id))
            for k in range(copies)
        ]
    order.shuffle(rows)

    batch = import_batch(
        app_engine,
        account_id=bank.account,
        batch_ref=f"prop-{uuid4()}",
        value_date=today,
        data=settlement_file(rows),
        actor="ops:tests",
    ).batch_id
    with domain_errors(), app_engine.begin() as conn:
        reconcile(conn, batch)

    with app_engine.connect() as conn:
        agreement = conn.execute(AGREEMENT, {"batch": batch, "account": bank.account}).one()
        outcomes = conn.execute(OUTCOMES, {"batch": batch}).all()
    assert agreement.bank_says == agreement.ledger_says
    for plan, payment in payments:
        found = sorted(o.outcome for o in outcomes if o.our_reference == str(payment.id))
        assert found == expected(plan), plan
