"""The reconciliation worker: an imported batch reaches it through the outbox and Redis,
and its run commits before the message is acknowledged (ADR-0004, ADR-0008)."""

from uuid import UUID

from delivery_helpers import crash, event_of, pending, sent, wait_until_unlocked, work
from ledger_sql import Payment
from redis import Redis
from settlement_sql import Bank, awaiting, bank_payment, india_today, row_for, settlement_file
from sqlalchemy import URL, Engine, text

from veriledger.events import relay, streams
from veriledger.events.models import Topic
from veriledger.events.posting import post_payment
from veriledger.ledger import service
from veriledger.ledger.service import domain_errors
from veriledger.reconciliation.service import RECONCILIATION, import_batch

TOPIC = Topic.SETTLEMENT_RECEIVED


def import_for(app_engine: Engine, bank: Bank, payment: Payment, amount: int) -> UUID:
    with app_engine.connect() as conn:
        today = india_today(conn)
    return import_batch(
        app_engine,
        account_id=bank.account,
        batch_ref=f"worker-{payment.id}",
        value_date=today,
        data=settlement_file([row_for(payment, amount=amount)]),
        actor="ops:tests",
    ).batch_id


def runs(app_engine: Engine, batch: UUID) -> int:
    with app_engine.connect() as conn:
        n: int = conn.execute(
            text("SELECT count(*) FROM reconciliation_run WHERE batch_id = :id"), {"id": batch}
        ).scalar_one()
    return n


def state_of(app_engine: Engine, payment: Payment) -> str:
    with app_engine.connect() as conn:
        state: str = conn.execute(
            text("SELECT state FROM payment_transaction WHERE id = :id"), {"id": payment.id}
        ).scalar_one()
    return state


def test_an_imported_batch_is_reconciled_by_the_worker(
    app_engine: Engine, delivery: Redis, bank: Bank
) -> None:
    with app_engine.begin() as conn:
        payment = awaiting(conn, bank)
    batch = import_for(app_engine, bank, payment, payment.amount_minor)
    relay.publish_pending(app_engine, delivery)
    event = event_of(app_engine, batch, TOPIC).id
    assert sent(delivery, streams.stream_of(TOPIC)) == [{"event_id": str(event)}]

    work(app_engine, delivery, RECONCILIATION)

    assert runs(app_engine, batch) == 1
    assert state_of(app_engine, payment) == "SETTLED"
    assert pending(delivery, TOPIC) == 0


def test_a_run_that_is_not_ready_is_retried_after_the_payment_is_posted(
    app_engine: Engine, delivery: Redis, bank: Bank
) -> None:
    with app_engine.begin() as conn:
        payment = awaiting(conn, bank)
        unposted = bank_payment(conn, bank)
    batch = import_for(app_engine, bank, payment, payment.amount_minor)
    relay.publish_pending(app_engine, delivery)

    work(app_engine, delivery, RECONCILIATION)
    assert runs(app_engine, batch) == 0
    assert pending(delivery, TOPIC) == 1  # kept for another attempt

    with domain_errors(), app_engine.begin() as conn:
        post_payment(conn, unposted.id)
    work(app_engine, delivery, RECONCILIATION)

    assert runs(app_engine, batch) == 1
    assert pending(delivery, TOPIC) == 0


def test_a_worker_killed_before_its_commit_leaves_nothing_and_the_retry_settles_once(
    app_engine: Engine, delivery: Redis, bank: Bank, app_test_url: URL, redis_test_url: str
) -> None:
    with app_engine.begin() as conn:
        payment = awaiting(conn, bank)
    fees_before = service.balance(app_engine, bank.fee_account).amount_minor
    batch = import_for(app_engine, bank, payment, payment.amount_minor - 50)
    relay.publish_pending(app_engine, delivery)

    crash("reconciliation-before-commit", app_test_url, redis_test_url)
    wait_until_unlocked(app_engine, event_of(app_engine, batch, TOPIC).id)
    assert runs(app_engine, batch) == 0
    assert state_of(app_engine, payment) == "AWAITING_SETTLEMENT"

    work(app_engine, delivery, RECONCILIATION)

    assert runs(app_engine, batch) == 1
    assert state_of(app_engine, payment) == "SETTLED"
    assert service.balance(app_engine, bank.fee_account).amount_minor == fees_before + 50
    assert pending(delivery, TOPIC) == 0
