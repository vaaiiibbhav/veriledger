"""Random settlement files against random payments (ADR-0008), then random resolutions
of their cases (ADR-0009).

For every batch, whatever the file holds:
- the bank account's movement in the ledger, from the matched payments and their fees,
  equals the file's net total for the matched lines;
- each line that names its payment ends as the matching rules say it should;
- once every case is resolved, the movement from matched payments, fees and approved
  decisions equals the file's net total for all of its lines.

Everything commits for real; each example opens its own bank account.

Budget: VERILEDGER_PROPERTY_PROFILE=ci runs 200 examples; the default is a quick run.
"""

import os
from dataclasses import dataclass
from random import Random
from uuid import UUID, uuid4

from hypothesis import given, settings
from hypothesis import strategies as st
from ledger_sql import Payment
from settlement_sql import Row, awaiting, india_today, open_bank, settlement_file
from sqlalchemy import Engine, text

from veriledger.cases import service as cases
from veriledger.cases.models import Outcome, Verdict
from veriledger.ledger import errors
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


RESOLVED_AGREEMENT = text(
    "WITH matched AS ("
    " SELECT m.payment_id, m.fee_entry_id FROM settlement_match m"
    " JOIN settlement_line l ON l.id = m.settlement_line_id WHERE l.batch_id = :batch),"
    " resolved AS ("
    " SELECT a.entry_id FROM case_approval a JOIN review_case c ON c.id = a.case_id"
    " JOIN reconciliation_exception x ON x.id = c.exception_id"
    " WHERE x.batch_id = :batch AND a.entry_id IS NOT NULL) "
    "SELECT"
    " (SELECT coalesce(sum(CASE direction WHEN 'IN' THEN amount_minor ELSE -amount_minor END), 0)"
    "  FROM settlement_line WHERE batch_id = :batch) AS bank_says,"
    " (SELECT coalesce(sum(CASE jl.direction WHEN 'DEBIT' THEN jl.amount_minor"
    "   ELSE -jl.amount_minor END), 0)"
    "  FROM journal_line jl JOIN journal_entry e ON e.id = jl.entry_id"
    "  WHERE jl.account_id = :account AND ("
    "   (e.transaction_id IN (SELECT payment_id FROM matched) AND e.reverses_entry_id IS NULL)"
    "   OR e.id IN (SELECT fee_entry_id FROM matched)"
    "   OR e.id IN (SELECT entry_id FROM resolved))) AS ledger_says"
)
CASES = text(
    "SELECT s.case_id, s.kind, x.payment_id, x.evidence, l.direction FROM review_case_status s "
    "JOIN reconciliation_exception x ON x.id = s.exception_id "
    "JOIN settlement_line l ON l.id = x.settlement_line_id "
    "WHERE x.batch_id = :batch ORDER BY s.case_id"
)
WAITING = text(
    "SELECT p.id FROM payment_transaction p WHERE p.state = 'AWAITING_SETTLEMENT' "
    "AND ((:direction = 'IN' AND p.debit_account_id = :account) "
    "  OR (:direction = 'OUT' AND p.credit_account_id = :account)) ORDER BY p.id"
)


def resolve(engine: Engine, case_id: int, outcome: Outcome, payment: UUID | None) -> None:
    """A maker proposes and a checker approves."""
    proposal = cases.decide(
        engine,
        case_id=case_id,
        outcome=outcome,
        payment_id=payment,
        reason="property test",
        client_id="maker",
        idempotency_key=f"d-{case_id}-{uuid4()}",
        actor="tests",
    )
    cases.answer(
        engine,
        decision_id=proposal.id,
        verdict=Verdict.APPROVED,
        reason="property test",
        client_id="checker",
        idempotency_key=f"a-{case_id}",
        actor="tests",
    )


def resolve_every_case(engine: Engine, account: UUID, batch: UUID, chance: Random) -> None:
    """Each case of the batch, resolved by a random outcome its kind allows. A choice that
    an earlier resolution made impossible is refused, and the line is written off."""
    with engine.connect() as conn:
        found = conn.execute(CASES, {"batch": batch}).all()
    for case in found:
        if case.kind == "AMOUNT_MISMATCH":
            resolve(engine, case.case_id, Outcome.MATCH_PAYMENT, case.payment_id)
            continue
        options: list[UUID] = []
        if case.kind == "AMBIGUOUS_MATCH":
            options = [UUID(p) for p in case.evidence["candidates"]]
        elif case.kind == "MISSING_INTERNALLY":
            with engine.connect() as conn:
                options = list(
                    conn.execute(
                        WAITING, {"direction": case.direction, "account": account}
                    ).scalars()
                )
        if options and chance.random() < 0.6:
            try:
                resolve(engine, case.case_id, Outcome.MATCH_PAYMENT, chance.choice(options))
                continue
            except (errors.OutcomeNotAllowedError, errors.PaymentNotOpenError):
                pass  # an earlier case settled the payment
        if _pending(engine, case.case_id):  # refused at approval, so still waiting
            _reject_pending(engine, case.case_id)
        resolve(engine, case.case_id, Outcome.WRITE_OFF, None)


def _pending(engine: Engine, case_id: int) -> bool:
    with engine.connect() as conn:
        return bool(
            conn.execute(
                text(
                    "SELECT EXISTS (SELECT 1 FROM case_decision d WHERE d.case_id = :c "
                    "AND NOT EXISTS (SELECT 1 FROM case_approval a WHERE a.decision_id = d.id))"
                ),
                {"c": case_id},
            ).scalar()
        )


def _reject_pending(engine: Engine, case_id: int) -> None:
    with engine.connect() as conn:
        decision = conn.execute(
            text(
                "SELECT d.id FROM case_decision d WHERE d.case_id = :c AND NOT EXISTS "
                "(SELECT 1 FROM case_approval a WHERE a.decision_id = d.id)"
            ),
            {"c": case_id},
        ).scalar_one()
    cases.answer(
        engine,
        decision_id=decision,
        verdict=Verdict.REJECTED,
        reason="no longer possible",
        client_id="checker",
        idempotency_key=f"r-{decision}",
        actor="tests",
    )


@settings(max_examples=EXAMPLES, deadline=None)
@given(plans=plans, extras=extras, chance=st.randoms(use_true_random=False))
def test_once_its_cases_are_resolved_a_batch_agrees_with_the_bank(
    admin_engine: Engine,
    app_engine: Engine,
    plans: list[Plan],
    extras: list[tuple[str, int]],
    chance: Random,
) -> None:
    """The bank account's movement for the batch, from matched payments, fees and the
    entries of approved decisions, equals the file's net total. Every approval commits,
    so the payment checks hold after each one."""
    with admin_engine.begin() as conn:
        bank = open_bank(conn, tolerance=TOLERANCE, differences=True)
    with app_engine.begin() as conn:
        payments = [awaiting(conn, bank, plan.direction, plan.amount) for plan in plans]
        today = india_today(conn)
    rows = [Row(f"x-{n}", d, amount) for n, (d, amount) in enumerate(extras)]
    for n, (plan, payment) in enumerate(zip(plans, payments, strict=True)):
        copies = {"twice": 2, "absent": 0}.get(plan.fate, 1)
        rows += [
            Row(f"p-{n}-{k}", plan.direction, line_amount(plan), str(payment.id))
            for k in range(copies)
        ]
    chance.shuffle(rows)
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

    resolve_every_case(app_engine, bank.account, batch, chance)

    with app_engine.connect() as conn:
        agreement = conn.execute(
            RESOLVED_AGREEMENT, {"batch": batch, "account": bank.account}
        ).one()
        open_cases = conn.execute(
            text(
                "SELECT count(*) FROM review_case_status s JOIN reconciliation_exception x "
                "ON x.id = s.exception_id WHERE x.batch_id = :b AND s.status = 'OPEN' "
                "AND x.settlement_line_id IS NOT NULL"
            ),
            {"b": batch},
        ).scalar_one()
    assert open_cases == 0
    assert agreement.bank_says == agreement.ledger_says
