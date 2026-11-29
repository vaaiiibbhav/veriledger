"""A few gauges in the Prometheus text format, written by hand."""

import logging
from typing import Any

from redis import Redis
from redis.exceptions import RedisError, ResponseError
from sqlalchemy import Engine, text

from veriledger.events import streams
from veriledger.events.models import Topic

log = logging.getLogger(__name__)

# The two open counts use partial indexes. The dead-lettered count scans the table,
# which only grows; it needs an index or a counter once that becomes slow.
OUTBOX = text(
    """
    SELECT (SELECT count(*) FROM outbox_events
             WHERE published_at IS NULL AND processed_at IS NULL
               AND dead_lettered_at IS NULL) AS unpublished,
           (SELECT count(*) FROM outbox_events
             WHERE processed_at IS NULL AND dead_lettered_at IS NULL) AS unprocessed,
           (SELECT COALESCE(extract(epoch FROM now() - min(created_at)), 0)
              FROM outbox_events
             WHERE published_at IS NULL AND processed_at IS NULL
               AND dead_lettered_at IS NULL) AS oldest_unpublished_seconds,
           (SELECT count(*) FROM outbox_events
             WHERE dead_lettered_at IS NOT NULL) AS dead_lettered
    """
)


def _stream_samples(redis: Redis) -> list[str]:
    samples = []
    for topic in Topic:
        stream = streams.stream_of(topic)
        try:
            groups: Any = redis.xinfo_groups(stream)
        except ResponseError:
            continue  # nothing has been sent on this topic yet
        for group in groups:
            labels = f'{{stream="{stream}",group="{group["name"]}"}}'
            if group["lag"] is not None:  # Redis cannot always compute it
                samples.append(f"veriledger_stream_lag{labels} {group['lag']}")
            samples.append(f"veriledger_stream_pending{labels} {group['pending']}")
    samples.append(f"veriledger_dlq_length {redis.xlen(streams.DEAD_LETTERS)}")
    return samples


def render(engine: Engine, redis: Redis) -> str:
    with engine.connect() as conn:
        outbox = conn.execute(OUTBOX).one()
    samples = [
        f"veriledger_outbox_unpublished {outbox.unpublished}",
        f"veriledger_outbox_unprocessed {outbox.unprocessed}",
        f"veriledger_outbox_oldest_unpublished_seconds {float(outbox.oldest_unpublished_seconds)}",
        f"veriledger_outbox_dead_lettered {outbox.dead_lettered}",
    ]
    try:
        samples += [*_stream_samples(redis), "veriledger_redis_up 1"]
    except RedisError:
        log.warning("metrics: Redis is unavailable", exc_info=True)
        samples.append("veriledger_redis_up 0")
    return "\n".join(samples) + "\n"
