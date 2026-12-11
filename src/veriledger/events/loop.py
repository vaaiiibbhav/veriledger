"""The loop that every worker process runs, and how one is started.

A step blocks for at most a second at a time, so Ctrl+C is noticed soon, on Windows
too. It may arrive in the middle of a message: that attempt stays counted, the
unfinished transaction rolls back, and the message is reclaimed later.
"""

import logging
import time
from collections.abc import Callable

from redis import Redis
from redis.exceptions import RedisError
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from veriledger.config import load_settings
from veriledger.db import make_engine
from veriledger.events import streams
from veriledger.ledger.errors import LedgerError

log = logging.getLogger("veriledger.events")

# One pass of a worker. It returns how long to pause before the next.
Step = Callable[[], float]


def serve(role: str, step: Step, *, sleep: Callable[[float], None] = time.sleep) -> None:
    """Run `step` until Ctrl+C, pausing for as long as it asks between runs."""
    try:
        while True:
            try:
                pause = step()
            except (SQLAlchemyError, RedisError, LedgerError):
                # An outage, not a bad event: unacknowledged messages come back.
                log.exception("%s pass failed; trying again", role)
                pause = 1.0
            sleep(pause)
    except KeyboardInterrupt:
        log.info("%s stopped", role)


def run(role: str, steps: Callable[[Engine, Redis], Step]) -> None:
    """Start a worker process with the settings from the environment."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = load_settings()
    step = steps(make_engine(settings.database_url), streams.connect(settings.redis_url))
    log.info("%s started", role)
    serve(role, step)
