"""What every rule must be, checked without a database: typed thresholds, bound values and
no clock."""

import re
from dataclasses import asdict, fields
from typing import Any

import pytest
from sqlalchemy import text

from veriledger.risk import engine
from veriledger.risk.models import RuleCode

VALID: dict[RuleCode, dict[str, Any]] = {
    RuleCode.DUPLICATE_PAYOUT: {"window_seconds": 600},
    RuleCode.VELOCITY_SPIKE: {
        "window_seconds": 3600,
        "history_seconds": 604800,
        "min_count": 5,
        "multiplier": 3.0,
    },
}


def test_every_rule_code_is_registered() -> None:
    assert set(engine.RULES) == set(RuleCode)


@pytest.mark.parametrize("code", RuleCode)
def test_valid_thresholds_are_taken_as_they_are(code: RuleCode) -> None:
    assert asdict(engine.parse_params(code, VALID[code])) == VALID[code]


def test_a_whole_number_is_a_valid_multiplier() -> None:
    raw = VALID[RuleCode.VELOCITY_SPIKE] | {"multiplier": 2}
    assert asdict(engine.parse_params(RuleCode.VELOCITY_SPIKE, raw)) == raw


@pytest.mark.parametrize(
    ("code", "change"),
    [
        (RuleCode.DUPLICATE_PAYOUT, {"window_seconds": 0}),
        (RuleCode.DUPLICATE_PAYOUT, {"window_seconds": -1}),
        (RuleCode.DUPLICATE_PAYOUT, {"window_seconds": 600.5}),
        (RuleCode.DUPLICATE_PAYOUT, {"window_seconds": "600"}),
        (RuleCode.DUPLICATE_PAYOUT, {"window_seconds": True}),
        (RuleCode.DUPLICATE_PAYOUT, {"window_seconds": None}),
        (RuleCode.DUPLICATE_PAYOUT, {"window_seconds": 1_000_000_001}),
        (RuleCode.DUPLICATE_PAYOUT, {"extra": 1}),
        (RuleCode.VELOCITY_SPIKE, {"min_count": 0}),
        (RuleCode.VELOCITY_SPIKE, {"min_count": 4.5}),
        (RuleCode.VELOCITY_SPIKE, {"multiplier": 0}),
        (RuleCode.VELOCITY_SPIKE, {"multiplier": float("inf")}),
        (RuleCode.VELOCITY_SPIKE, {"multiplier": float("nan")}),
        (RuleCode.VELOCITY_SPIKE, {"history_seconds": 3599}),  # shorter than the window
    ],
)
def test_a_bad_threshold_is_an_error(code: RuleCode, change: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match=code):
        engine.parse_params(code, VALID[code] | change)


@pytest.mark.parametrize("raw", [{}, [600], None, "600"])
def test_missing_thresholds_are_an_error_not_a_default(raw: object) -> None:
    with pytest.raises(ValueError, match="takes exactly these thresholds"):
        engine.parse_params(RuleCode.DUPLICATE_PAYOUT, raw)


@pytest.mark.parametrize("code", RuleCode)
def test_a_rule_binds_its_subject_and_each_threshold_and_nothing_else(code: RuleCode) -> None:
    """No threshold is written into the SQL."""
    bound = set(text(engine.rule_sql(code)).compile().params)
    assert bound == {"entry_id"} | {field.name for field in fields(engine.RULES[code].params)}


CLOCK_OR_CHANCE = re.compile(
    r"\b(now|clock_timestamp|statement_timestamp|transaction_timestamp|timeofday|random|"
    r"current_date|current_time|current_timestamp|localtime|localtimestamp)\b",
    re.IGNORECASE,
)


@pytest.mark.parametrize("code", RuleCode)
def test_a_rule_never_reads_the_clock_or_chance(code: RuleCode) -> None:
    """Replaying an event next week must ask the same question."""
    statement = re.sub(r"--.*", "", engine.rule_sql(code))
    assert CLOCK_OR_CHANCE.findall(statement) == []
