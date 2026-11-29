"""The loop the relay and the worker run: an outage pauses it and does not end it."""

import logging
from collections.abc import Iterator

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy.exc import OperationalError

from veriledger.events.__main__ import serve


def test_an_outage_is_logged_and_survived(caplog: pytest.LogCaptureFixture) -> None:
    outcomes: Iterator[BaseException | float] = iter(
        [
            OperationalError("SELECT 1", None, Exception("database down")),
            RedisConnectionError("redis down"),
            0.25,
            KeyboardInterrupt(),
        ]
    )
    pauses: list[float] = []

    def step() -> float:
        outcome = next(outcomes)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    with caplog.at_level(logging.INFO):
        serve("relay", step, sleep=pauses.append)

    assert pauses == [1.0, 1.0, 0.25]
    assert caplog.text.count("pass failed") == 2
    assert "relay stopped" in caplog.text
