"""The model's features, computed without a database, against a slow version that applies
each definition directly to every payout."""

import math
import statistics
import time
from datetime import UTC, datetime, timedelta
from uuid import UUID

from hypothesis import given, settings
from hypothesis import strategies as st

from veriledger.risk.model import FEATURE_LOOKBACK, FEATURES, Payout, compute_features

START = datetime(2026, 1, 1, tzinfo=UTC)
ACCOUNTS = [UUID(int=1), UUID(int=2)]
HOUR, DAY = timedelta(hours=1), timedelta(days=1)


def by_definition(payouts: list[Payout], since: datetime) -> dict[UUID, list[float]]:
    """Each feature straight from its definition, by looking at every payout."""
    found = {}
    for payout in payouts:
        if payout.posted_at < since:
            continue
        now = payout.posted_at
        mine = [p for p in payouts if p.account_id == payout.account_id]
        before = [p for p in mine if p.posted_at < now]

        def within(
            span: timedelta, now: datetime = now, before: list[Payout] = before
        ) -> list[Payout]:
            return [p for p in before if p.posted_at >= now - span]

        amounts = [p.amount_minor for p in within(FEATURE_LOOKBACK)]
        deviation = statistics.stdev(amounts) if len(amounts) >= 2 else 0.0
        z_score = (payout.amount_minor - statistics.mean(amounts)) / deviation if deviation else 0.0
        order = (now, payout.entry_id)
        earlier = [p for p in mine if (p.posted_at, p.entry_id) < order]
        previous = max(earlier, key=lambda p: (p.posted_at, p.entry_id), default=None)
        lookback = FEATURE_LOOKBACK.total_seconds()
        gap = min((now - previous.posted_at).total_seconds(), lookback) if previous else lookback
        utc = now.astimezone(UTC)
        seconds = utc.hour * 3600 + utc.minute * 60 + utc.second + utc.microsecond / 1e6
        turn = 2 * math.pi * seconds / 86_400
        paid_before = [p for p in within(FEATURE_LOOKBACK) if p.counterparty == payout.counterparty]
        found[payout.entry_id] = [
            math.log(payout.amount_minor),
            z_score,
            math.sin(turn),
            math.cos(turn),
            float(len(within(HOUR))),
            float(len(within(DAY))),
            math.log1p(gap),
            float(not paid_before),
        ]
    return found


# Times on a 30-minute grid over five weeks, so that payouts land exactly an hour, a
# day and 30 days apart, and at the same instant, often.
moments = st.integers(min_value=0, max_value=35 * 48).map(
    lambda n: START + n * timedelta(minutes=30)
)
payouts = st.lists(
    st.builds(
        Payout,
        entry_id=st.uuids(),
        posted_at=moments,
        account_id=st.sampled_from(ACCOUNTS),
        amount_minor=st.integers(min_value=1, max_value=4),
        counterparty=st.sampled_from(["a", "b", "c"]),
    ),
    max_size=40,
    unique_by=lambda payout: payout.entry_id,
)


@settings(max_examples=300, deadline=None)
@given(payouts=payouts, since=moments)
def test_the_features_are_what_their_definitions_say(
    payouts: list[Payout], since: datetime
) -> None:
    expected = by_definition(payouts, since)
    found = compute_features(payouts, since=since)
    assert sorted(row.entry_id for row in found) == sorted(expected)
    for row in found:
        for name, value, wanted in zip(FEATURES, row.features, expected[row.entry_id], strict=True):
            assert math.isclose(value, wanted, rel_tol=1e-9, abs_tol=1e-9), (name, value, wanted)


def test_rows_come_out_in_posting_order_and_only_from_since_on() -> None:
    planted = [
        Payout(UUID(int=10 + n), START + timedelta(minutes=5 * (3 - n)), ACCOUNTS[n % 2], 5, "a")
        for n in range(4)
    ]
    found = compute_features(planted, since=START + timedelta(minutes=5))
    assert [row.posted_at for row in found] == [START + timedelta(minutes=m) for m in (5, 10, 15)]


def test_the_cost_grows_with_the_number_of_payouts_not_with_their_square() -> None:
    """200,000 payouts of one account, a second apart: a day's window holds them all, so
    any work per payout in proportion to its window would take hours."""
    many = [
        Payout(UUID(int=n), START + timedelta(seconds=n), ACCOUNTS[0], 100 + n % 7, f"cp-{n % 9}")
        for n in range(200_000)
    ]
    began = time.perf_counter()
    found = compute_features(many, since=START)
    assert len(found) == len(many)
    assert time.perf_counter() - began < 20
