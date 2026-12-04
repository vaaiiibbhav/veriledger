"""The rules against their first versions, kept in tests/rule_oracles as the definition.
Those ask the plainest question, once per candidate payout, and grow with the square of
an account's payouts. On generated payouts the rules must flag the same entries, against
the same related entry, with the same evidence."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import seeding
from hypothesis import given, settings
from hypothesis import strategies as st
from risk_helpers import accounts
from sqlalchemy import Connection, Engine, text

from veriledger.risk import engine
from veriledger.risk.models import RuleCode

ORACLES = Path(__file__).parents[1] / "rule_oracles"
BASE = datetime(2031, 6, 1, tzinfo=UTC)
# Thresholds scaled down so that a few payouts on a 5-minute grid reach every edge:
# exactly a window apart, exactly a history back, ties, and the comparison's boundary.
SMALL: dict[RuleCode, engine.Params] = {
    RuleCode.DUPLICATE_PAYOUT: engine.DuplicatePayoutParams(window_seconds=600),
    RuleCode.VELOCITY_SPIKE: engine.VelocitySpikeParams(
        window_seconds=600, history_seconds=1800, min_count=2, multiplier=1.5
    ),
}
# The first version also listed up to 100 entries of each velocity window. That list is
# gone: in a burst it was most of the evidence, and the window's bounds name the same
# payouts.
DROPPED = {"window_entry_ids"}


@dataclass(frozen=True)
class Planned:
    minute: int
    wallet: int
    amount: int
    counterparty: str
    kind: str
    reversed: bool


planned = st.lists(
    st.builds(
        Planned,
        minute=st.integers(min_value=0, max_value=24).map(lambda n: 5 * n),
        wallet=st.sampled_from([0, 0, 0, 1]),
        # Mostly alike, so that twins, and twins exactly a window apart, are common.
        amount=st.sampled_from([1, 1, 1, 2]),
        counterparty=st.sampled_from(["a", "a", "a", "b"]),
        kind=st.sampled_from(["PAYOUT", "PAYOUT", "PAYOUT", "PAYMENT"]),
        reversed=st.sampled_from([False, False, False, True]),
    ),
    min_size=1,
    max_size=25,
)


def answer(conn: Connection, statement: str, code: RuleCode, entry: UUID) -> list[Any]:
    rows = conn.execute(text(statement), engine.bindings(SMALL[code], entry))
    found = [
        (
            row.entry_id,
            row.related_entry_id,
            {key: value for key, value in row.evidence.items() if key not in DROPPED},
        )
        for row in rows
    ]
    return sorted(found, key=lambda match: (str(match[0]), str(match[1])))


def test_the_rules_flag_what_their_first_versions_flag(
    admin_engine: Engine, app_engine: Engine
) -> None:
    oracle = {code: (ORACLES / f"{code.lower()}.sql").read_text("utf-8") for code in RuleCode}
    flags = {code: 0 for code in RuleCode}

    # The same examples every run, so a run in CI can be repeated exactly.
    @settings(max_examples=60, deadline=None, derandomize=True, database=None)
    @given(plan=planned)
    def same_answers(plan: list[Planned]) -> None:
        wallets = [accounts(app_engine), accounts(app_engine)]
        with seeding.seeding(admin_engine) as conn:
            payouts = [
                seeding.Payout(
                    *wallets[p.wallet],
                    BASE + timedelta(minutes=p.minute),
                    amount_minor=p.amount,
                    counterparty=p.counterparty,
                    kind=p.kind,
                )
                for p in plan
            ]
            entries = seeding.plant(conn, payouts)
            reversals = [
                seeding.reverse(conn, entry, BASE + timedelta(minutes=p.minute, seconds=30))
                for entry, p in zip(entries, plan, strict=True)
                if p.reversed
            ]
        with app_engine.connect() as conn:
            # This compares answers, which no plan can change. The first versions are
            # estimated so costly that PostgreSQL compiles each run to machine code
            # first, about 300 ms here, which would make this test take minutes.
            conn.execute(text("SET LOCAL jit = off"))
            for entry in [*entries, *reversals]:
                for code in RuleCode:
                    found = answer(conn, engine.rule_sql(code), code, entry)
                    assert found == answer(conn, oracle[code], code, entry), (code, entry)
                    flags[code] += len(found)

    same_answers()
    # The comparison means something only if the generated payouts raise flags.
    assert all(count >= 10 for count in flags.values()), flags
