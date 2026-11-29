"""One pass of a consumer: take messages and handle each exactly once in effect
(ADR-0004).

For each message:
1. count the attempt, in its own transaction, so that a handler that kills its process
   still reaches the limit;
2. run the handler and close the event, in a second transaction;
3. acknowledge, only after that commit.
"""

import logging
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from redis import Redis
from redis.exceptions import ResponseError
from sqlalchemy import Connection, Engine, text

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
# Held until the transaction ends, so two workers never run one event at once.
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
    reclaimed: list[tuple[str, dict[str, str]]] = list(reply[1])
    new: list[tuple[str, dict[str, str]]] = []
    if len(reclaimed) < batch:
        wait = None if reclaimed or not block_ms else block_ms  # BLOCK 0 would never return
        fresh: Any = redis.xreadgroup(
            group, consumer, {stream: ">"}, count=batch - len(reclaimed), block=wait
        )
        for _, read in fresh or []:
            new += read
    for message_id, fields in reclaimed:
        _deliver(engine, redis, subscription, message_id, fields, reclaimed=True)
    for message_id, fields in new:
        _deliver(engine, redis, subscription, message_id, fields, reclaimed=False)
    return len(reclaimed) + len(new)


def _deliver(
    engine: Engine,
    redis: Redis,
    subscription: Subscription,
    message_id: str,
    fields: dict[str, str],
    *,
    reclaimed: bool,
) -> None:
    event_id = streams.event_id_of(fields)
    claimed = None
    if event_id is not None:
        with engine.begin() as conn:
            claimed = conn.execute(
                COUNT_ATTEMPT, {"id": event_id, "topic": subscription.topic}
            ).first()
    if event_id is None or claimed is None:
        log.info("dropping message %s: it names no open event", message_id)
    elif claimed.attempts > MAX_ATTEMPTS:
        if not reclaimed:
            # A duplicate of a message that another worker may be handling right now:
            # between counting the last attempt and locking the event, nothing shows
            # that it is running. Left unacknowledged, this comes back after the
            # reclaim delay, when that attempt has finished or its worker has died.
            return
        report = f"not run again: {MAX_ATTEMPTS} earlier attempts did not finish"
        _dead_letter(engine, redis, subscription, event_id, claimed.aggregate_id, report)
    else:
        try:
            _handle(engine, subscription, event_id, claimed.aggregate_id)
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
                with engine.begin() as conn:
                    conn.execute(MARK_FAILED_ATTEMPT, {"id": event_id, "report": report})
                return  # not acknowledged, so it is reclaimed and tried again
            _dead_letter(engine, redis, subscription, event_id, claimed.aggregate_id, report)
    _ack(redis, subscription.topic, message_id)


def _handle(engine: Engine, subscription: Subscription, event_id: int, aggregate_id: UUID) -> None:
    try:
        with domain_errors(), engine.begin() as conn:  # the ledger checks run at commit
            if conn.execute(LOCK_OPEN, {"id": event_id}).first() is None:
                return  # another worker closed it
            subscription.handle(conn, aggregate_id)
            conn.execute(MARK_PROCESSED, {"id": event_id})
    except subscription.rejects as rejection:
        if subscription.on_reject is None:
            raise
        log.info("event %s for %s was rejected: %s", event_id, aggregate_id, rejection.code)
        with domain_errors(), engine.begin() as conn:
            if conn.execute(LOCK_OPEN, {"id": event_id}).first() is None:
                return
            subscription.on_reject(conn, aggregate_id, rejection.code)
            conn.execute(MARK_PROCESSED, {"id": event_id})


def _dead_letter(
    engine: Engine,
    redis: Redis,
    subscription: Subscription,
    event_id: int,
    aggregate_id: UUID,
    report: str,
) -> None:
    with engine.begin() as conn:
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
