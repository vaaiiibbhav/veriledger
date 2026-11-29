"""Run one delivery process:  python -m veriledger.events relay | posting

The risk worker is a process of its own, `python -m veriledger.risk`, so that nothing
here ever loads risk code.
"""

import argparse
import logging
import os
import time
from collections.abc import Sequence
from datetime import timedelta

from redis import Redis
from sqlalchemy import Engine

from veriledger.events import consumer, loop, relay
from veriledger.events.posting import POSTING

log = logging.getLogger("veriledger.events")

BATCH = 100
POLL_SECONDS = 0.5
REDRIVE_EVERY_SECONDS = 30.0
# Longer than the consumers' reclaim time, so a crashed consumer's message is retried
# from its pending list before anything is sent again.
REDRIVE_AFTER = timedelta(seconds=60)


def relay_steps(engine: Engine, redis: Redis) -> loop.Step:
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


def posting_steps(engine: Engine, redis: Redis) -> loop.Step:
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
    loop.run(role, ROLES[role])


if __name__ == "__main__":
    main()
