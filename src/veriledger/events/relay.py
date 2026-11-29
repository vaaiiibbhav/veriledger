"""The relay: sends outbox events to Redis Streams, at least once (ADR-0004).

A crash after XADD and before commit sends an event again. Consumers make that
harmless.
"""

from collections.abc import Sequence
from datetime import timedelta
from typing import Any

from redis import Redis
from sqlalchemy import Connection, Engine, Row, text

from veriledger.events import streams
from veriledger.events.models import Topic

# SKIP LOCKED: relays running side by side each take different rows.
UNPUBLISHED = text(
    "SELECT id, topic FROM outbox_events "
    "WHERE published_at IS NULL AND processed_at IS NULL AND dead_lettered_at IS NULL "
    "ORDER BY id LIMIT :batch FOR UPDATE SKIP LOCKED"
)
# Sent a while ago and still open: the message may have been lost.
LOST = text(
    "SELECT id, topic FROM outbox_events "
    "WHERE topic = :topic AND processed_at IS NULL AND dead_lettered_at IS NULL "
    "AND published_at < now() - :older_than "
    "ORDER BY id LIMIT :batch FOR UPDATE SKIP LOCKED"
)
MARK_PUBLISHED = text(
    "UPDATE outbox_events SET published_at = now(), publish_count = publish_count + 1 "
    "WHERE id = :id"
)


def publish_pending(engine: Engine, redis: Redis, *, batch: int = 100) -> int:
    """Send events that were never sent. Returns how many."""
    with engine.begin() as conn:
        return _send(conn, redis, conn.execute(UNPUBLISHED, {"batch": batch}).all())


def republish_lost(engine: Engine, redis: Redis, *, older_than: timedelta, batch: int = 100) -> int:
    """Send again the open events whose messages seem to be gone. Returns how many."""
    sent = 0
    for topic in Topic:
        # While anything is still waiting, the consumer will get there, and sending
        # again would only add duplicates behind it.
        if streams.has_undelivered(redis, topic):
            continue
        with engine.begin() as conn:
            wanted = {"topic": topic, "older_than": older_than, "batch": batch}
            sent += _send(conn, redis, conn.execute(LOST, wanted).all())
    return sent


def _send(conn: Connection, redis: Redis, rows: Sequence[Row[Any]]) -> int:
    for row in rows:
        # The id alone: consumers read everything else from the database.
        redis.xadd(streams.stream_of(row.topic), {"event_id": str(row.id)})
        conn.execute(MARK_PUBLISHED, {"id": row.id})
    return len(rows)
