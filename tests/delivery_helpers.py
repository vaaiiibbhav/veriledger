"""Helpers for tests that move events through the outbox, Redis and the consumers."""

import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from ledger_sql import funded_wallet, inr, open_account, wait_for
from redis import Redis
from sqlalchemy import URL, Engine, Row, text
from sqlalchemy.exc import OperationalError

from veriledger.events import consumer, streams
from veriledger.events.models import Topic
from veriledger.events.posting import POSTING
from veriledger.intake.models import PaymentKind
from veriledger.intake.service import PaymentRequest, submit_payment
from veriledger.ledger import service

CRASH_PROCESS = Path(__file__).with_name("crash_process.py")


@dataclass(frozen=True)
class Submitted:
    payment_id: UUID
    wallet: UUID
    sink: UUID


def submit_funded(engine: Engine, *, amount: int = 40, balance: int = 100) -> Submitted:
    """An accepted payment of `amount` from a wallet holding `balance`."""
    with engine.begin() as conn:
        wallet, _ = funded_wallet(conn, balance)
        sink = open_account(conn)
    request = PaymentRequest(
        f"ref-{uuid4()}", PaymentKind.PAYMENT, wallet, sink, inr(amount), None, "delivery test"
    )
    result = submit_payment(
        engine, client_id="tests", idempotency_key=str(uuid4()), actor="tests", request=request
    )
    return Submitted(result.payment_id, wallet, sink)


def submit_payout(
    engine: Engine, wallet: UUID, sink: UUID, *, amount: int = 40, counterparty: str = "cp-1"
) -> UUID:
    request = PaymentRequest(
        f"ref-{uuid4()}",
        PaymentKind.PAYOUT,
        wallet,
        sink,
        inr(amount),
        counterparty,
        "delivery test",
    )
    result = submit_payment(
        engine, client_id="tests", idempotency_key=str(uuid4()), actor="tests", request=request
    )
    return result.payment_id


def drain(engine: Engine, redis: Redis, subscription: consumer.Subscription) -> None:
    """Work until nothing is left, retries included."""
    while work(engine, redis, subscription):
        pass


def state_of(engine: Engine, payment_id: UUID) -> tuple[str, str | None]:
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT state, error_code FROM payment_transaction WHERE id = :id"),
            {"id": payment_id},
        ).one()
    return row.state, row.error_code


def entries_for(engine: Engine, payment_id: UUID) -> int:
    with engine.connect() as conn:
        count: int = conn.execute(
            text("SELECT count(*) FROM journal_entry WHERE transaction_id = :id"),
            {"id": payment_id},
        ).scalar_one()
    return count


def assert_posted_once(engine: Engine, submitted: Submitted, *, amount: int = 40) -> None:
    assert state_of(engine, submitted.payment_id) == ("AWAITING_SETTLEMENT", None)
    assert entries_for(engine, submitted.payment_id) == 1
    assert service.balance(engine, submitted.sink) == inr(amount)


def event_of(engine: Engine, aggregate_id: UUID, topic: Topic = Topic.TXN_ACCEPTED) -> Row[Any]:
    with engine.connect() as conn:
        return conn.execute(
            text("SELECT * FROM outbox_events WHERE aggregate_id = :id AND topic = :topic"),
            {"id": aggregate_id, "topic": topic},
        ).one()


def sent(redis: Redis, stream: str = "vl:txn.accepted") -> list[dict[str, str]]:
    entries: Any = redis.xrange(stream)
    return [fields for _, fields in entries]


def pending(redis: Redis, topic: Topic = Topic.TXN_ACCEPTED) -> int:
    summary: Any = redis.xpending(streams.stream_of(topic), streams.GROUPS[topic])
    count: int = summary["pending"]
    return count


def work(
    engine: Engine,
    redis: Redis,
    subscription: consumer.Subscription = POSTING,
    *,
    name: str = "worker-1",
) -> int:
    """One pass of a worker that reclaims unacknowledged messages at once."""
    return consumer.consume_once(
        engine, redis, subscription, consumer=name, block_ms=100, reclaim_idle_ms=0
    )


def crash(point: str, database_url: URL, redis_url: str) -> None:
    """Run `crash_process.py` and require that it died at its crash point."""
    env = os.environ | {
        "VERILEDGER_DATABASE_URL": database_url.render_as_string(hide_password=False),
        "VERILEDGER_REDIS_URL": redis_url,
    }
    finished = subprocess.run(  # noqa: S603  (this interpreter, a script in this folder)
        [sys.executable, str(CRASH_PROCESS), point],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert finished.returncode == 17, finished.stderr


def wait_until_unlocked(engine: Engine, event_id: int) -> None:
    """After a crash the server needs a moment to notice and release the dead session's
    locks: the row lock, and the lock on the event."""

    def unlocked() -> bool:
        try:
            with engine.connect() as conn:
                conn.execute(
                    text("SELECT 1 FROM outbox_events WHERE id = :id FOR UPDATE NOWAIT"),
                    {"id": event_id},
                )
                # Released again when this transaction ends.
                free: bool = conn.execute(
                    text("SELECT pg_try_advisory_xact_lock(:id)"), {"id": event_id}
                ).scalar_one()
        except OperationalError:
            return False
        return free

    assert wait_for(unlocked)
