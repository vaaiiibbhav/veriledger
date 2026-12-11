"""The deterministic rules (ADR-0006). Each is one SQL file in `rules/` that is given one
entry and returns the entries it flags because of it. A rule only reads; `evaluate`
records what the rules find.
"""

import logging
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import Connection, select, text
from sqlalchemy.dialects.postgresql import insert

from veriledger.risk.models import Anomaly, FlagSource, RiskRuleConfig, RuleCode

log = logging.getLogger(__name__)

RULES_DIR = Path(__file__).with_name("rules")
# Keeps every interval and cast built from a threshold in range.
LARGEST_THRESHOLD = 1_000_000_000


@dataclass(frozen=True)
class DuplicatePayoutParams:
    window_seconds: int


@dataclass(frozen=True)
class VelocitySpikeParams:
    window_seconds: int
    history_seconds: int
    min_count: int
    multiplier: float

    def __post_init__(self) -> None:
        if self.history_seconds < self.window_seconds:
            raise ValueError(f"{RuleCode.VELOCITY_SPIKE}: the history is shorter than the window")


Params = DuplicatePayoutParams | VelocitySpikeParams


@dataclass(frozen=True)
class Rule:
    version: int  # raised whenever the meaning of the query changes
    params: type[Params]


RULES: Mapping[RuleCode, Rule] = {
    RuleCode.DUPLICATE_PAYOUT: Rule(1, DuplicatePayoutParams),
    # 2: the evidence names the window by its bounds, no longer by up to 100 of its ids.
    RuleCode.VELOCITY_SPIKE: Rule(2, VelocitySpikeParams),
}


@dataclass(frozen=True)
class Match:
    entry_id: UUID  # the entry to flag, which is not always the one that was asked about
    related_entry_id: UUID | None
    evidence: dict[str, Any]


def parse_params(code: RuleCode, raw: object) -> Params:
    """The thresholds, or ValueError. Nothing is defaulted, ignored or converted."""
    kind = RULES[code].params
    wanted = {field.name: field.type for field in fields(kind)}
    if not isinstance(raw, dict) or set(raw) != set(wanted):
        raise ValueError(f"{code} takes exactly these thresholds: {', '.join(wanted)}")
    for name, declared in wanted.items():
        value = raw[name]
        accepted = (int,) if declared is int else (int, float)
        # bool is an int to Python. NaN fails both comparisons.
        if (
            isinstance(value, bool)
            or not isinstance(value, accepted)
            or not 0 < value <= LARGEST_THRESHOLD
        ):
            what = "integer" if declared is int else "number"
            raise ValueError(
                f"{code}: {name} must be a positive {what}, at most {LARGEST_THRESHOLD}"
            )
    return kind(**raw)


def load_params(conn: Connection, code: RuleCode) -> Params:
    raw = conn.execute(
        select(RiskRuleConfig.params).where(RiskRuleConfig.rule_code == code)
    ).scalar_one()
    return parse_params(code, raw)


def rule_sql(code: RuleCode) -> str:
    return (RULES_DIR / f"{code.lower()}.sql").read_text(encoding="utf-8")


def bindings(params: Params, entry_id: UUID) -> dict[str, Any]:
    return {"entry_id": entry_id} | asdict(params)


def matches(conn: Connection, code: RuleCode, params: Params, entry_id: UUID) -> list[Match]:
    rows = conn.execute(text(rule_sql(code)), bindings(params, entry_id))
    return [Match(row.entry_id, row.related_entry_id, row.evidence) for row in rows]


@dataclass(frozen=True)
class RuleFlag:
    """A flag a rule raised, not yet written."""

    code: RuleCode
    entry_id: UUID
    related_entry_id: UUID | None
    evidence: dict[str, Any]


# A statement binds at most 65,535 values, and a flag takes 6 of them.
_FLAGS_PER_STATEMENT = 1_000


def find(conn: Connection, entry_id: UUID) -> list[RuleFlag]:
    """What every rule finds for the entry, with the thresholds that found it. Reads
    only, so a caller can do slow work after this and before it writes anything."""
    found = []
    for code in RULES:
        params = load_params(conn, code)
        evidence = {"params": asdict(params)}
        found += [
            RuleFlag(code, m.entry_id, m.related_entry_id, m.evidence | evidence)
            for m in matches(conn, code, params, entry_id)
        ]
    return found


def record(conn: Connection, flags: Sequence[RuleFlag]) -> int:
    """Write the flags. One that exists already is left as it is, so writing again
    changes nothing. Returns how many are new.

    Always in rule order, then entry order: two workers writing the same flags then wait
    for each other, where in opposite orders they could deadlock."""
    rule_order = list(RULES)
    ordered = sorted(flags, key=lambda flag: (rule_order.index(flag.code), flag.entry_id))
    new = 0
    for code in rule_order:
        mine = [flag for flag in ordered if flag.code is code]
        for start in range(0, len(mine), _FLAGS_PER_STATEMENT):
            rows = [
                {
                    "source": FlagSource.RULE,
                    "rule_code": code,
                    "rule_version": RULES[code].version,
                    "entry_id": flag.entry_id,
                    "related_entry_id": flag.related_entry_id,
                    "evidence": flag.evidence,
                }
                for flag in mine[start : start + _FLAGS_PER_STATEMENT]
            ]
            added = conn.execute(
                insert(Anomaly).values(rows).on_conflict_do_nothing().returning(Anomaly.entry_id)
            ).scalars()
            for flagged in added:
                new += 1
                log.info("entry %s flagged by %s", flagged, code)
    return new
