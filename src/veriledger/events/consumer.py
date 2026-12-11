"""One pass of a consumer: take messages and handle each exactly once in effect
(ADR-0004).

For each message, while owning its event so that no other worker touches it:
1. count the attempt, in its own transaction, so that a handler that kills its process
   still reaches the limit;
2. run the handler and close the event, in a second transaction;
3. acknowledge, only after that commit.
"""

import logging
import traceback
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from redis import Redis
from redis.exceptions import ResponseError
from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import SQLAlchemyError

from veriledger.events import streams
from veriledger.events.models import Topic
from veriledger.ledger.errors import LedgerError
from veriledger.ledger.service import domain_errors

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 5
MAX_REPORT = 8000

COUNT_ATTEMPT = text(
    "UPDATE outbox_events SET attempts = attempts + 1 "
    "WHERE id = :id AND topic = :topic "
    "AND processed_at IS NULL AND dead_lettered_at IS NULL "
    "RETURNING aggregate_id, attempts"
)
# One session owns an event for a whole delivery, across its transactions. So nothing
# else can count an attempt, or give up on the event, while an attempt is under way. A
# worker that dies loses its session, and the lock with it. Event ids are the only
# advisory-lock keys this database uses.
TAKE_EVENT = text("SELECT pg_try_advisory_lock(:id)")
RELEASE_EVENT = text("SELECT pg_advisory_unlock(:id)")
# Held until the transaction ends.
LOCK_OPEN = text(
    "SELECT id FROM outbox_events "
    "WHERE id = :id AND processed_at IS NULL AND dead_lettered_at IS NULL FOR UPDATE"
)
MARK_PROCESSED = text("UPDATE outbox_events SET processed_at = now() WHERE id = :id")
MARK_FAILED_ATTEMPT = text("UPDATE outbox_events SET last_error = :report WHERE id = :id")
MARK_DEAD = text(
    "UPDATE outbox_events SET dead_lettered_at = now(), last_error = :report WHERE id = :id"
)

Handle = Callable[[Connection, UUID], None]


@dataclass(frozen=True)
class Subscription:
    """What a consumer does with the events of one topic."""

    topic: Topic
    handle: Handle
    # Errors that are business outcomes rather than failures, and how to record one.
    rejects: tuple[type[LedgerError], ...] = ()
    on_reject: Callable[[Connection, UUID, str], None] | None = None
    on_dead_letter: Handle | None = None


def consume_once(
    engine: Engine,
    redis: Redis,
    subscription: Subscription,
    *,
    consumer: str,
    block_ms: int = 1000,
    reclaim_idle_ms: int = 30_000,
    batch: int = 10,
) -> int:
    """Reclaim messages left unacknowledged for `reclaim_idle_ms`, then read new ones,
    waiting up to `block_ms` if there is nothing at all. Returns how many were taken."""
    topic = subscription.topic
    stream, group = streams.stream_of(topic), streams.GROUPS[topic]
    reply: Any  # redis-py's own types are too wide for either reply
    try:
        reply = redis.xautoclaim(
            stream, group, consumer, min_idle_time=reclaim_idle_ms, start_id="0-0", count=batch
        )
    except ResponseError as error:
        if not str(error).startswith("NOGROUP"):
            raise
        streams.ensure_group(redis, topic)  # a new or flushed Redis
        reply = ["0-0", [], []]
    messages: list[tuple[str, dict[str, str]]] = list(reply[1])
    if len(messages) < batch:
        wait = None if messages or not block_ms else block_ms  # BLOCK 0 would never return
        fresh: Any = redis.xreadgroup(
            group, consumer, {stream: ">"}, count=batch - len(messages), block=wait
        )
        for _, read in fresh or []:
            messages += read
    for message_id, fields in messages:
        _deliver(engine, redis, subscription, message_id, fields)
    return len(messages)


def _deliver(
    engine: Engine,
    redis: Redis,
    subscription: Subscription,
    message_id: str,
    fields: dict[str, str],
) -> None:
    event_id = streams.event_id_of(fields)
    if event_id is None:
        log.info("dropping message %s: it names no event", message_id)
    else:
        with _owning(engine, event_id) as session:
            if session is None:
                return  # another worker has the event: this message comes back later
            if not _attempt(session, redis, subscription, event_id):
                return  # not acknowledged, so it is reclaimed and tried again
    _ack(redis, subscription.topic, message_id)


@contextmanager
def _owning(engine: Engine, event_id: int) -> Iterator[Connection | None]:
    """A session that owns the event until the block ends, or None if another has it."""
    with engine.connect() as conn:
        with conn.begin():
            owned = conn.execute(TAKE_EVENT, {"id": event_id}).scalar_one()
        if not owned:
            yield None
            return
        try:
            yield conn
        finally:
            try:
                conn.rollback()
                with conn.begin():
                    conn.execute(RELEASE_EVENT, {"id": event_id})
            except SQLAlchemyError:
                conn.invalidate()  # never pool a session that may still hold the lock
                raise


def _attempt(conn: Connection, redis: Redis, subscription: Subscription, event_id: int) -> bool:
    """One attempt at an event this session owns. True if its message is finished with."""
    with conn.begin():
        claimed = conn.execute(COUNT_ATTEMPT, {"id": event_id, "topic": subscription.topic}).first()
    if claimed is None:
        log.info("dropping a message: event %s is not open on this stream", event_id)
        return True
    if claimed.attempts > MAX_ATTEMPTS:
        # Nobody else has the event, so those attempts are over and none of them
        # finished: their workers died or lost the database.
        report = f"not run again: {MAX_ATTEMPTS} earlier attempts did not finish"
        _dead_letter(conn, redis, subscription, event_id, claimed.aggregate_id, report)
        return True
    try:
        _handle(conn, subscription, event_id, claimed.aggregate_id)
    except Exception as error:  # whatever the failure, it counts against the limit
        report = describe(error)
        log.warning(
            "event %s for %s failed on attempt %s:\n%s",
            event_id,
            claimed.aggregate_id,
            claimed.attempts,
            report,
        )
        if claimed.attempts < MAX_ATTEMPTS:
            with conn.begin():
                conn.execute(MARK_FAILED_ATTEMPT, {"id": event_id, "report": report})
            return False
        _dead_letter(conn, redis, subscription, event_id, claimed.aggregate_id, report)
    return True


def _handle(
    conn: Connection, subscription: Subscription, event_id: int, aggregate_id: UUID
) -> None:
    try:
        with domain_errors(), conn.begin():  # the ledger checks run at commit
            if conn.execute(LOCK_OPEN, {"id": event_id}).first() is None:
                return
            subscription.handle(conn, aggregate_id)
            conn.execute(MARK_PROCESSED, {"id": event_id})
    except subscription.rejects as rejection:
        if subscription.on_reject is None:
            raise
        log.info("event %s for %s was rejected: %s", event_id, aggregate_id, rejection.code)
        with domain_errors(), conn.begin():
            if conn.execute(LOCK_OPEN, {"id": event_id}).first() is None:
                return
            subscription.on_reject(conn, aggregate_id, rejection.code)
            conn.execute(MARK_PROCESSED, {"id": event_id})


def _dead_letter(
    conn: Connection,
    redis: Redis,
    subscription: Subscription,
    event_id: int,
    aggregate_id: UUID,
    report: str,
) -> None:
    with conn.begin():
        if conn.execute(LOCK_OPEN, {"id": event_id}).first() is None:
            return
        # Before the commit: a crash now can repeat the dead letter, but not lose it.
        redis.xadd(
            streams.DEAD_LETTERS,
            {
                "event_id": str(event_id),
                "topic": subscription.topic,
                "aggregate_id": str(aggregate_id),
                "attempts": str(MAX_ATTEMPTS),
                "error": report,
            },
        )
        if subscription.on_dead_letter is not None:
            subscription.on_dead_letter(conn, aggregate_id)
        conn.execute(MARK_DEAD, {"id": event_id, "report": report})
    log.error("event %s for %s was dead-lettered", event_id, aggregate_id)


def _ack(redis: Redis, topic: Topic, message_id: str) -> None:
    stream = streams.stream_of(topic)
    redis.xack(stream, streams.GROUPS[topic], message_id)
    redis.xdel(stream, message_id)  # safe with one group per stream


def describe(error: BaseException) -> str:
    """The failure and its causes, with the innermost frames of each. A database error
    is reduced to its primary message and constraint name: in the rest of its text,
    PostgreSQL quotes row values."""
    parts = []
    current: BaseException | None = error
    while current is not None:
        original = getattr(current, "orig", current)
        diag = getattr(original, "diag", None)
        message = (
            str(current)
            if diag is None
            else f"{diag.message_primary} (constraint: {diag.constraint_name})"
        )
        frames = "".join(traceback.format_tb(current.__traceback__, limit=-8))
        parts.append(
            f"{type(current).__name__}: {message}\nTraceback (most recent call last):\n{frames}"
        )
        hidden = current.__suppress_context__
        current = current.__cause__ or (None if hidden else current.__context__)
    return "\ncaused by:\n".join(parts)[:MAX_REPORT]
