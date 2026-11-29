"""Stream names, and the Redis calls that the relay, consumers and metrics share."""

from typing import Any

from redis import Redis
from redis.backoff import NoBackoff
from redis.exceptions import ResponseError
from redis.retry import Retry

from veriledger.events.models import Topic

DEAD_LETTERS = "vl:dlq"
_LARGEST_ID = 2**63 - 1
# One group per stream: one `processed_at` per event is then enough (ADR-0004).
GROUPS = {Topic.TXN_ACCEPTED: "cg:posting", Topic.RISK_EVALUATE: "cg:risk"}


def stream_of(topic: str) -> str:
    return f"vl:{topic}"


def connect(url: str) -> Redis:
    # No hidden retries: the relay calls Redis while it holds row locks, and its
    # timeouts stay well under the database's idle-in-transaction limit.
    return Redis.from_url(
        url,
        decode_responses=True,
        socket_timeout=5,
        socket_connect_timeout=2,
        retry=Retry(NoBackoff(), 0),
    )


def ensure_group(redis: Redis, topic: Topic) -> None:
    """Create the topic's stream and group if either is missing. A new group starts at
    the beginning, so nothing already on the stream is skipped."""
    try:
        redis.xgroup_create(stream_of(topic), GROUPS[topic], id="0", mkstream=True)
    except ResponseError as error:
        if not str(error).startswith("BUSYGROUP"):
            raise


def event_id_of(fields: dict[str, str]) -> int | None:
    """The outbox id a message names. Messages are untrusted: anything but a plausible
    id is None."""
    value = fields.get("event_id", "")
    if value.isascii() and value.isdigit() and int(value) <= _LARGEST_ID:
        return int(value)
    return None


def waiting_events(redis: Redis, topic: Topic, *, limit: int) -> list[int] | None:
    """The events with a message still waiting for the topic's group, or None if more
    than `limit` messages wait."""
    ensure_group(redis, topic)
    stream = stream_of(topic)
    groups: Any = redis.xinfo_groups(stream)  # redis-py's own types are too wide
    [last] = [g["last-delivered-id"] for g in groups if g["name"] == GROUPS[topic]]
    waiting: Any = redis.xrange(stream, min=f"({last}", count=limit + 1)
    if len(waiting) > limit:
        return None
    return [event for _, fields in waiting if (event := event_id_of(fields)) is not None]
