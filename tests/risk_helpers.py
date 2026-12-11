"""Helpers for the risk tests: payouts, seeded or really posted, and what a rule makes of
them."""

import random
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from ledger_sql import credit, debit, insert_payment, open_account, post, set_state
from sqlalchemy import Connection, Engine, text

from veriledger.risk import engine
from veriledger.risk.models import RuleCode

# Where seeded history is anchored. Each test uses its own new accounts.
BASE = datetime(2026, 3, 1, 12, tzinfo=UTC)

Found = set[tuple[UUID, UUID | None]]


def at(seconds: float) -> datetime:
    return BASE + timedelta(seconds=seconds)


def accounts(app_engine: Engine, currency: str = "INR") -> tuple[UUID, UUID]:
    """A wallet to pay out of, and where the money goes. Neither limits its balance."""
    with app_engine.begin() as conn:
        return (
            open_account(conn, allow_negative=True, currency=currency),
            open_account(conn, allow_negative=True, currency=currency),
        )


def evaluate(conn: Connection, entry: UUID) -> int:
    """What the risk worker does with the rules: find, then record. New flags only."""
    return engine.record(conn, engine.find(conn, entry))


def found_in_a_hurry(conn: Connection, code: RuleCode, entry: UUID) -> Found:
    """The rule's answer on this connection with a 1.5 s statement timeout, where the
    real one is 10 s, and the least working memory PostgreSQL allows: a plan whose cost
    depends on what fits in memory then shows it on small data. Ends with the caller's
    transaction."""
    conn.execute(text("ANALYZE journal_entry, journal_line, payment_transaction"))
    conn.execute(text("SET LOCAL statement_timeout = '1500ms'"))
    conn.execute(text("SET LOCAL work_mem = '64kB'"))
    params = engine.load_params(conn, code)
    return {(m.entry_id, m.related_entry_id) for m in engine.matches(conn, code, params, entry)}


def analyze(admin_engine: Engine) -> None:
    """A bulk load leaves the planner's statistics behind; autovacuum would catch up."""
    with admin_engine.begin() as conn:
        conn.execute(text("ANALYZE journal_entry, journal_line, payment_transaction"))


def found(
    app_engine: Engine, code: RuleCode, entry: UUID, params: engine.Params | None = None
) -> Found:
    """(flagged entry, related entry) as the rule answers for `entry`, writing nothing."""
    with app_engine.connect() as conn:
        used = params or engine.load_params(conn, code)
        return {(m.entry_id, m.related_entry_id) for m in engine.matches(conn, code, used, entry)}


def found_by_sql(app_engine: Engine, code: RuleCode, statement: str, entry: UUID) -> Found:
    """The same through a statement of the test's own, for a deliberately broken one."""
    with app_engine.connect() as conn:
        params = engine.load_params(conn, code)
        rows = conn.execute(text(statement), engine.bindings(params, entry))
        return {(row.entry_id, row.related_entry_id) for row in rows}


def accepted_payout(
    app_engine: Engine,
    wallet: UUID,
    sink: UUID,
    *,
    amount: int = 500,
    counterparty: str = "cp-1",
) -> UUID:
    with app_engine.begin() as conn:
        return insert_payment(
            conn,
            kind="PAYOUT",
            counterparty_ref=counterparty,
            debit_account_id=wallet,
            credit_account_id=sink,
            amount_minor=amount,
        )


def post_in(
    conn: Connection, payment_id: UUID, wallet: UUID, sink: UUID, amount: int = 500
) -> UUID:
    """Settle an accepted payout on the caller's transaction, as the posting worker does."""
    set_state(conn, payment_id, "AWAITING_SETTLEMENT")
    return post(conn, [debit(wallet, amount), credit(sink, amount)], payment=payment_id)


FLAGS = text(
    "SELECT entry_id, related_entry_id FROM reconciliation_anomalies "
    "WHERE rule_code = :code AND entry_id = ANY(:entries)"
)


def flags_in_any_order(
    app_engine: Engine, code: RuleCode, entries: Sequence[UUID], *, orders: int = 5
) -> list[Found]:
    """The flags that result from evaluating every entry twice, in several shuffled
    orders. Each order is rolled back, so each starts from no flags."""
    results = []
    shuffler = random.Random(uuid4().int)  # noqa: S311  (an order, not a secret)
    for _ in range(orders):
        order = list(entries) * 2
        shuffler.shuffle(order)
        with app_engine.connect() as conn:
            for entry in order:
                evaluate(conn, entry)
            rows = conn.execute(FLAGS, {"code": code, "entries": list(entries)})
            results.append({(row.entry_id, row.related_entry_id) for row in rows})
            conn.rollback()
    return results
