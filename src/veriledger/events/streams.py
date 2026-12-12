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
GROUPS = {
    Topic.TXN_ACCEPTED: "cg:posting",
    Topic.RISK_EVALUATE: "cg:risk",
    Topic.SETTLEMENT_RECEIVED: "cg:recon",
}


def stream_of(topic: str) -> str:
    return f"vl:{topic}"


def connect(url: str) -> Redis:
    # No hidden retries: the relay calls Redis while it holds row locks, and its
    # timeouts stay well under the database's idle-in-transaction limit.
    return Redis.from_url(
        url,
        decode_responses=True,
        # Anyone who can write to Redis can send bytes that are not text. Replaced,
        # they make a message that names no event; refused, they would stop the reader.
        encoding_errors="replace",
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
    # The length first: int() itself raises on a few thousand digits.
    if len(value) <= len(str(_LARGEST_ID)) and value.isascii() and value.isdigit():
        number = int(value)
        return number if number <= _LARGEST_ID else None
    return None


def events_on_stream(redis: Redis, topic: Topic, *, limit: int) -> list[int] | None:
    """The events that still have a message on the topic's stream, waiting or pending,
    or None if it holds more than `limit` messages. Consumers delete a message once
    they are done with it."""
    entries: Any = redis.xrange(stream_of(topic), count=limit + 1)
    if len(entries) > limit:
        return None
    return [event for _, fields in entries if (event := event_id_of(fields)) is not None]
