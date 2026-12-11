"""Run the risk worker:  python -m veriledger.risk

It trains the model when it starts and every hour after that, between messages. A
training that fails is tried again after a minute.
"""

import os
import time
from collections.abc import Callable

from redis import Redis
from sqlalchemy import Engine

from veriledger.events import consumer, loop
from veriledger.risk.worker import RiskHandler

RETRAIN_EVERY_SECONDS = 3600.0
RETRY_TRAINING_AFTER_SECONDS = 60.0


def risk_steps(
    engine: Engine, redis: Redis, *, clock: Callable[[], float] = time.monotonic
) -> loop.Step:
    name = f"risk-{os.getpid()}"
    handler = RiskHandler()
    subscription = handler.subscription()
    next_training = 0.0

    def step() -> float:
        nonlocal next_training
        if clock() >= next_training:
            trained = handler.retrain(engine)
            wait = RETRAIN_EVERY_SECONDS if trained else RETRY_TRAINING_AFTER_SECONDS
            next_training = clock() + wait
        consumer.consume_once(engine, redis, subscription, consumer=name, block_ms=1000)
        return 0.0  # it waited for messages itself

    return step


if __name__ == "__main__":
    loop.run("risk", risk_steps)
