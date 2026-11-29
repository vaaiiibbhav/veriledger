"""Stream names, and the Redis calls that the relay, consumers and metrics share."""

from typing import Any

from redis import Redis
from redis.backoff import NoBackoff
from redis.exceptions import ResponseError
from redis.retry import Retry

from veriledger.events.models import Topic

DEAD_LETTERS = "vl:dlq"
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


def has_undelivered(redis: Redis, topic: Topic) -> bool:
    """Whether anything on the stream is still waiting for its group. Asked this way,
    rather than through XINFO's lag, because Redis cannot always compute a lag."""
    ensure_group(redis, topic)
    stream = stream_of(topic)
    groups: Any = redis.xinfo_groups(stream)  # redis-py's own types are too wide
    [last] = [g["last-delivered-id"] for g in groups if g["name"] == GROUPS[topic]]
    return bool(redis.xrange(stream, min=f"({last}", count=1))
