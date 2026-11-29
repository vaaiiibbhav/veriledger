"""Run one delivery process:  python -m veriledger.events relay | posting

Each blocks for at most a second at a time, so Ctrl+C stops it between messages, on
Windows too.
"""

import argparse
import logging
import os
import time
from collections.abc import Callable, Sequence
from datetime import timedelta

from redis import Redis
from redis.exceptions import RedisError
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from veriledger.config import load_settings
from veriledger.db import make_engine
from veriledger.events import consumer, relay, streams
from veriledger.events.posting import POSTING
from veriledger.ledger.errors import LedgerError

log = logging.getLogger("veriledger.events")

BATCH = 100
POLL_SECONDS = 0.5
REDRIVE_EVERY_SECONDS = 30.0
# Longer than the consumers' reclaim time, so a crashed consumer's message is retried
# from its pending list before anything is sent again.
REDRIVE_AFTER = timedelta(seconds=60)


def relay_steps(engine: Engine, redis: Redis) -> Callable[[], float]:
    """A relay pass. It returns how long to pause before the next one."""
    next_redrive = 0.0

    def step() -> float:
        nonlocal next_redrive
        sent = relay.publish_pending(engine, redis, batch=BATCH)
        if time.monotonic() >= next_redrive:
            again = relay.republish_lost(engine, redis, older_than=REDRIVE_AFTER, batch=BATCH)
            if again:
                log.warning("sent %s events again: their messages seemed lost", again)
            next_redrive = time.monotonic() + REDRIVE_EVERY_SECONDS
        return 0.0 if sent == BATCH else POLL_SECONDS

    return step


def posting_steps(engine: Engine, redis: Redis) -> Callable[[], float]:
    name = f"posting-{os.getpid()}"

    def step() -> float:
        consumer.consume_once(engine, redis, POSTING, consumer=name, block_ms=1000)
        return 0.0  # it waited for messages itself

    return step


ROLES = {"relay": relay_steps, "posting": posting_steps}


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m veriledger.events")
    parser.add_argument("role", choices=ROLES)
    role = parser.parse_args(argv).role
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = load_settings()
    step = ROLES[role](make_engine(settings.database_url), streams.connect(settings.redis_url))
    log.info("%s started", role)
    try:
        while True:
            try:
                pause = step()
            except (SQLAlchemyError, RedisError, LedgerError):
                # An outage, not a bad event: unacknowledged messages come back.
                log.exception("%s pass failed; trying again", role)
                pause = 1.0
            time.sleep(pause)
    except KeyboardInterrupt:
        log.info("%s stopped", role)


if __name__ == "__main__":
    main()
