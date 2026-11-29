"""The risk worker, and what makes its flags advice: whatever happens to it, the ledger
and the payments are as the posting left them."""

from typing import Any
from uuid import UUID

import pytest
import seeding
from delivery_helpers import drain, event_of, sent, state_of, submit_payout
from ledger_sql import balance, funded_wallet, open_account
from redis import Redis
from risk_helpers import accounts, at
from sqlalchemy import URL, Engine, text

from veriledger.db import make_engine
from veriledger.events import relay
from veriledger.events.models import Topic
from veriledger.events.posting import POSTING
from veriledger.risk import engine
from veriledger.risk.worker import RISK, evaluate_entry

SETTLED = ("AWAITING_SETTLEMENT", None)


def two_identical_payouts(app_engine: Engine) -> tuple[UUID, UUID, list[UUID]]:
    """A wallet holding 100, and two accepted payouts of 40 from it to one payee."""
    with app_engine.begin() as conn:
        wallet, _ = funded_wallet(conn, 100)
        sink = open_account(conn)
    return wallet, sink, [submit_payout(app_engine, wallet, sink) for _ in range(2)]


def post_them(app_engine: Engine, redis: Redis) -> None:
    relay.publish_pending(app_engine, redis)
    drain(app_engine, redis, POSTING)


def evaluate_them(app_engine: Engine, redis: Redis) -> None:
    relay.publish_pending(app_engine, redis)
    drain(app_engine, redis, RISK)


def entry_of(app_engine: Engine, payment: UUID) -> UUID:
    with app_engine.connect() as conn:
        entry: UUID = conn.execute(
            text("SELECT id FROM journal_entry WHERE transaction_id = :id"), {"id": payment}
        ).scalar_one()
    return entry


def flags_on(app_engine: Engine, payments: list[UUID]) -> list[Any]:
    with app_engine.connect() as conn:
        return list(
            conn.execute(
                text(
                    "SELECT f.id, f.rule_code, e.transaction_id FROM reconciliation_anomalies f "
                    "JOIN journal_entry e ON e.id = f.entry_id "
                    "WHERE e.transaction_id = ANY(:payments)"
                ),
                {"payments": payments},
            )
        )


LEDGER = text(
    "SELECT l.id, l.entry_id, l.account_id, l.direction, l.amount_minor FROM journal_line l "
    "WHERE l.account_id = ANY(:accounts) ORDER BY l.id"
)


def ledger_and_payments(app_engine: Engine, accounts_: list[UUID], payments: list[UUID]) -> Any:
    with app_engine.connect() as conn:
        lines = conn.execute(LEDGER, {"accounts": accounts_}).all()
        balances = [balance(conn, account) for account in accounts_]
    return lines, balances, [state_of(app_engine, payment) for payment in payments]


def test_a_repeated_payout_is_flagged_after_it_has_posted(
    app_engine: Engine, delivery: Redis
) -> None:
    _, _, payments = two_identical_payouts(app_engine)
    post_them(app_engine, delivery)
    assert flags_on(app_engine, payments) == []

    evaluate_them(app_engine, delivery)

    [flag] = flags_on(app_engine, payments)
    assert flag.rule_code == "DUPLICATE_PAYOUT"
    assert flag.transaction_id in payments
    for payment in payments:
        event = event_of(app_engine, entry_of(app_engine, payment), Topic.RISK_EVALUATE)
        assert (event.processed_at is not None, event.attempts) == (True, 1)
    with app_engine.connect() as conn:
        logged = conn.execute(
            text(
                "SELECT db_role, actor FROM audit_log "
                "WHERE table_name = 'reconciliation_anomalies' AND row_id = :id"
            ),
            {"id": str(flag.id)},
        ).one()
    assert tuple(logged) == ("veriledger_app", "system:risk")


def test_an_event_that_is_processed_a_second_time_adds_no_flag(
    app_engine: Engine, delivery: Redis
) -> None:
    """With the event reopened, `processed_at` no longer stops it. Only the unique flag
    does."""
    _, _, payments = two_identical_payouts(app_engine)
    post_them(app_engine, delivery)
    evaluate_them(app_engine, delivery)
    before = flags_on(app_engine, payments)
    entries = [entry_of(app_engine, payment) for payment in payments]
    with app_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE outbox_events SET processed_at = NULL, published_at = NULL "
                "WHERE topic = 'risk.evaluate' AND aggregate_id = ANY(:entries)"
            ),
            {"entries": entries},
        )

    evaluate_them(app_engine, delivery)

    assert flags_on(app_engine, payments) == before
    assert all(
        event_of(app_engine, entry, Topic.RISK_EVALUATE).processed_at is not None
        for entry in entries
    )


def test_a_broken_rule_changes_nothing_in_the_ledger(
    app_engine: Engine, delivery: Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: object) -> None:
        raise RuntimeError("this rule is broken")

    monkeypatch.setattr(engine, "matches", broken)
    wallet, sink, payments = two_identical_payouts(app_engine)
    post_them(app_engine, delivery)
    posted = ledger_and_payments(app_engine, [wallet, sink], payments)
    assert (posted[1], posted[2]) == ([20, 80], [SETTLED, SETTLED])

    evaluate_them(app_engine, delivery)  # five attempts each, then the dead-letter stream

    assert ledger_and_payments(app_engine, [wallet, sink], payments) == posted
    assert flags_on(app_engine, payments) == []
    for payment in payments:
        event = event_of(app_engine, entry_of(app_engine, payment), Topic.RISK_EVALUATE)
        assert (event.dead_lettered_at is not None, event.attempts) == (True, 5)
        assert "this rule is broken" in event.last_error
    dead = [m["topic"] for m in sent(delivery, "vl:dlq")]
    assert len(dead) >= len(payments)
    assert set(dead) == {"risk.evaluate"}


def test_a_stopped_risk_worker_holds_nothing_up(app_engine: Engine, delivery: Redis) -> None:
    wallet, sink, payments = two_identical_payouts(app_engine)
    post_them(app_engine, delivery)
    relay.publish_pending(app_engine, delivery)

    assert [state_of(app_engine, p) for p in payments] == [SETTLED, SETTLED]
    with app_engine.connect() as conn:
        assert [balance(conn, wallet), balance(conn, sink)] == [20, 80]
    for payment in payments:
        event = event_of(app_engine, entry_of(app_engine, payment), Topic.RISK_EVALUATE)
        assert (event.published_at is not None, event.processed_at) == (True, None)


WRITTEN_IN_THIS_TRANSACTION = text(
    "SELECT relname FROM pg_stat_xact_user_tables WHERE n_tup_ins + n_tup_upd + n_tup_del > 0"
)


def test_the_handler_writes_only_flags_and_their_audit_rows(
    app_engine: Engine, app_test_url: URL, admin_engine: Engine
) -> None:
    """The delivery columns are the consumer's own. This is a property of the code: the
    role could write more (ADR-0006)."""
    pair = accounts(app_engine)
    planted = [seeding.Payout(*pair, at(s), amount_minor=500) for s in (0, 300)]
    _, second = seeding.seed(admin_engine, planted)
    # A new connection: PostgreSQL holds a session's counts for a while after it
    # commits, so a pooled one would still show what earlier tests wrote.
    fresh = make_engine(app_test_url)
    try:
        with fresh.begin() as conn:
            evaluate_entry(conn, second)
            written = set(conn.execute(WRITTEN_IN_THIS_TRANSACTION).scalars())
    finally:
        fresh.dispose()
    assert written == {"reconciliation_anomalies", "audit_log"}
