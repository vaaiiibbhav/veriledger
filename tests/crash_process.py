"""Run one relay or worker step in a separate process and kill it at a chosen point,
with no cleanup at all, as a crash would. Usage: python crash_process.py <point>

The database and Redis come from the usual environment variables.
"""

import os
import sys
from dataclasses import replace
from typing import Any

from veriledger.config import require_database_url, require_env
from veriledger.db import make_engine
from veriledger.events import consumer, relay, streams
from veriledger.events.posting import POSTING

CRASHED = 17


def die(*_args: Any, **_kwargs: Any) -> None:
    os._exit(CRASHED)


def main(point: str) -> None:
    engine = make_engine(require_database_url("VERILEDGER_DATABASE_URL"))
    redis = streams.connect(require_env("VERILEDGER_REDIS_URL"))
    if point == "relay-after-xadd":  # published, but the commit never happens
        real_xadd = redis.xadd

        def xadd_then_die(*args: Any, **kwargs: Any) -> None:
            real_xadd(*args, **kwargs)
            die()

        redis.xadd = xadd_then_die  # type: ignore[method-assign,assignment]
        relay.publish_pending(engine, redis)
        return
    subscription = POSTING
    if point == "worker-before-ack":  # committed, but never acknowledged
        consumer._ack = die
    elif point == "worker-in-handler":
        subscription = replace(POSTING, handle=die)
    else:
        raise SystemExit(f"unknown crash point {point!r}")
    consumer.consume_once(
        engine, redis, subscription, consumer="doomed", block_ms=1000, reclaim_idle_ms=0
    )


if __name__ == "__main__":
    main(sys.argv[1])
