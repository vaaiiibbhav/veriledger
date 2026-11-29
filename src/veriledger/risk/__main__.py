"""Run the risk worker:  python -m veriledger.risk"""

import os

from redis import Redis
from sqlalchemy import Engine

from veriledger.events import consumer, loop
from veriledger.risk.worker import RISK


def risk_steps(engine: Engine, redis: Redis) -> loop.Step:
    name = f"risk-{os.getpid()}"

    def step() -> float:
        consumer.consume_once(engine, redis, RISK, consumer=name, block_ms=1000)
        return 0.0  # it waited for messages itself

    return step


if __name__ == "__main__":
    loop.run("risk", risk_steps)
