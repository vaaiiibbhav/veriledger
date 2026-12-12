"""VELOCITY_SPIKE: a window holds `c` payouts from one account, with c >= min_count and
c > multiplier * b, where b is the mean number per window over the history before it. The
payout that ends the window is flagged.

With the starting thresholds the window is an hour and the history 7 days, so 168
windows. Five payouts are a spike unless 3 * history / 168 >= 5, that is, from 280
payouts of history."""

import dataclasses
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
import seeding
from risk_helpers import (
    accepted_payout,
    accounts,
    at,
    flags_in_any_order,
    found,
    found_by_sql,
    found_in_a_hurry,
    post_in,
)
from sqlalchemy import Engine, text

from veriledger.risk import engine
from veriledger.risk.models import RuleCode

RULE = RuleCode.VELOCITY_SPIKE
FIVE = (0.0, 600.0, 1200.0, 1800.0, 2400.0)
HOUR = 3600
WEEK = 7 * 24 * HOUR
# Where the history of the window that ends at the fifth payout begins.
HISTORY_START = FIVE[-1] - HOUR - WEEK
MICROSECOND = timedelta(microseconds=1)


@pytest.fixture
def pair(app_engine: Engine) -> tuple[UUID, UUID]:
    return accounts(app_engine)


def burst(pair: tuple[UUID, UUID], offsets: tuple[float, ...] = FIVE) -> list[seeding.Payout]:
    """Payouts that no other rule would pair up: each has its own amount and payee."""
    return [
        seeding.Payout(*pair, at(s), amount_minor=100 + n, counterparty=f"cp-{n}")
        for n, s in enumerate(offsets)
    ]


def history(pair: tuple[UUID, UUID], count: int) -> list[seeding.Payout]:
    """Quiet history: 2000 seconds apart, so no window of it holds more than two, and
    all of it more than one window before the burst."""
    return [
        seeding.Payout(*pair, at(-3700 - 2000 * n), amount_minor=10_000 + n, counterparty="h")
        for n in range(count)
    ]


def one_at(pair: tuple[UUID, UUID], when: datetime) -> seeding.Payout:
    return seeding.Payout(*pair, when, amount_minor=7, counterparty="edge")


def test_the_payout_that_completes_a_spike_is_flagged_whichever_is_asked_about(
    admin_engine: Engine, app_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    entries = seeding.seed(admin_engine, burst(pair))
    fifth = {(entries[4], None)}
    assert [found(app_engine, RULE, entry) for entry in entries] == [fifth] * 5


def test_four_payouts_are_below_the_minimum(
    admin_engine: Engine, app_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    entries = seeding.seed(admin_engine, burst(pair, FIVE[:4]))
    assert [found(app_engine, RULE, entry) for entry in entries] == [set()] * 4


def test_an_account_with_no_history_has_a_baseline_of_zero_not_of_nothing(
    admin_engine: Engine, app_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    """An average over no rows would be NULL, and `c > 3 * NULL` is never true: a new
    account could then never be flagged."""
    entries = seeding.seed(admin_engine, burst(pair))
    with app_engine.connect() as conn:
        [match] = engine.matches(conn, RULE, engine.load_params(conn, RULE), entries[4])
    evidence = match.evidence
    assert (evidence["window_count"], evidence["history_count"]) == (5, 0)
    assert evidence["baseline_per_window"] == 0
    assert evidence["debit_account_id"] == str(pair[0])
    # The bounds name the payouts that were counted; the window ends at the flagged one.
    assert set(evidence) == {
        "debit_account_id",
        "window_start",
        "window_end",
        "window_count",
        "history_start",
        "history_count",
        "baseline_per_window",
    }
    assert datetime.fromisoformat(evidence["window_end"]) == at(FIVE[-1])
    assert datetime.fromisoformat(evidence["window_start"]) == at(FIVE[-1] - HOUR)
    assert datetime.fromisoformat(evidence["history_start"]) == at(HISTORY_START)


BASELINE = "CAST(:multiplier AS numeric) * c.history_count"


def test_without_a_zero_baseline_a_new_accounts_spike_is_missed(
    admin_engine: Engine, app_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    """The baseline is a count. Were it an average over the rows of history, a new
    account would have none: NULL, and `count > 3 * NULL` is never true."""
    entries = seeding.seed(admin_engine, burst(pair))
    statement = engine.rule_sql(RULE)
    assert statement.count(BASELINE) == 1
    as_an_average = statement.replace(
        BASELINE, "CAST(:multiplier AS numeric) * NULLIF(c.history_count, 0)"
    )
    assert found_by_sql(app_engine, RULE, statement, entries[4]) == {(entries[4], None)}
    assert found_by_sql(app_engine, RULE, as_an_average, entries[4]) == set()


def test_each_payout_from_the_minimum_on_is_flagged(
    admin_engine: Engine, app_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    entries = seeding.seed(admin_engine, burst(pair, (0, 100, 200, 300, 400, 500, 600)))
    assert found(app_engine, RULE, entries[0]) == {(entry, None) for entry in entries[4:]}


@pytest.mark.parametrize(
    ("last", "spike"),
    [(at(HOUR), True), (at(HOUR) + MICROSECOND, False)],
    ids=["exactly one window after the first", "just over"],
)
def test_the_window_includes_both_of_its_ends(
    admin_engine: Engine,
    app_engine: Engine,
    pair: tuple[UUID, UUID],
    last: datetime,
    spike: bool,
) -> None:
    entries = seeding.seed(admin_engine, [*burst(pair, FIVE[:4]), one_at(pair, last)])
    expected = {(entries[4], None)} if spike else set()
    assert found(app_engine, RULE, entries[4]) == expected
    assert found(app_engine, RULE, entries[0]) == expected  # the same, looking forward


def test_a_payout_at_the_start_of_the_window_is_not_also_history(
    admin_engine: Engine, app_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    """With 279 of history, counting the edge payout there too would make 280 and end
    the spike."""
    planted = [*history(pair, 279), *burst(pair, (FIVE[-1] - HOUR, *FIVE[1:]))]
    entries = seeding.seed(admin_engine, planted)
    assert found(app_engine, RULE, entries[-1]) == {(entries[-1], None)}


def test_money_coming_into_the_account_is_not_a_payout_from_it(
    admin_engine: Engine, app_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    wallet, sink = pair
    inward = [
        dataclasses.replace(p, debit_account=sink, credit_account=wallet)
        for p in burst(pair, FIVE[2:])
    ]
    entries = seeding.seed(admin_engine, [*burst(pair, FIVE[:2]), *inward])
    assert [found(app_engine, RULE, entry) for entry in entries] == [set()] * 5


def test_five_reversals_are_not_a_spike_on_the_account_they_debit(
    admin_engine: Engine, app_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    with seeding.seeding(admin_engine) as conn:
        entries = seeding.plant(conn, burst(pair))
        reversals = [seeding.reverse(conn, entry, at(2500)) for entry in entries]
    assert [found(app_engine, RULE, r) for r in reversals] == [set()] * 5


@pytest.mark.parametrize("kind", ["PAYMENT", "TRANSFER"])
def test_only_payouts_are_counted(
    admin_engine: Engine, app_engine: Engine, pair: tuple[UUID, UUID], kind: str
) -> None:
    planted = burst(pair)
    planted[2] = dataclasses.replace(planted[2], kind=kind)
    entries = seeding.seed(admin_engine, planted)
    assert [found(app_engine, RULE, entry) for entry in entries] == [set()] * 5


def test_only_the_same_account_is_counted(
    admin_engine: Engine, app_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    planted = [*burst(pair, FIVE[:4]), *burst(accounts(app_engine), FIVE[4:])]
    entries = seeding.seed(admin_engine, planted)
    assert [found(app_engine, RULE, entry) for entry in entries] == [set()] * 5


def test_a_reversed_payout_and_its_reversal_are_not_counted(
    admin_engine: Engine, app_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    with seeding.seeding(admin_engine) as conn:
        entries = seeding.plant(conn, burst(pair))
        reversal = seeding.reverse(conn, entries[2], at(2000))
    assert [found(app_engine, RULE, e) for e in [*entries, reversal]] == [set()] * 6


@pytest.mark.parametrize(
    ("quiet", "spike"),
    [(279, True), (280, False)],
    ids=["just above three times the baseline", "exactly three times: not above it"],
)
def test_a_busy_account_needs_more_than_the_multiple_of_its_own_baseline(
    admin_engine: Engine,
    app_engine: Engine,
    pair: tuple[UUID, UUID],
    quiet: int,
    spike: bool,
) -> None:
    entries = seeding.seed(admin_engine, [*history(pair, quiet), *burst(pair)])
    fifth = entries[-1]
    assert found(app_engine, RULE, fifth) == ({(fifth, None)} if spike else set())


@pytest.mark.parametrize(
    ("edge", "spike"),
    [(at(HISTORY_START), False), (at(HISTORY_START) - MICROSECOND, True)],
    ids=["at the start of the history", "just before it"],
)
def test_the_history_includes_its_start(
    admin_engine: Engine,
    app_engine: Engine,
    pair: tuple[UUID, UUID],
    edge: datetime,
    spike: bool,
) -> None:
    planted = [*history(pair, 279), one_at(pair, edge), *burst(pair)]
    entries = seeding.seed(admin_engine, planted)
    fifth = entries[-1]
    assert found(app_engine, RULE, fifth) == ({(fifth, None)} if spike else set())


def test_another_accounts_history_is_not_this_ones_baseline(
    admin_engine: Engine, app_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    planted = [*history(accounts(app_engine), 300), *burst(pair)]
    entries = seeding.seed(admin_engine, planted)
    assert found(app_engine, RULE, entries[-1]) == {(entries[-1], None)}


@pytest.mark.parametrize(
    "change", [{"min_count": 6}, {"window_seconds": 2399}, {"multiplier": 3.1}]
)
def test_every_threshold_is_used(
    admin_engine: Engine, app_engine: Engine, pair: tuple[UUID, UUID], change: dict[str, Any]
) -> None:
    """279 payouts of history make five a spike only just, so a stricter multiplier ends
    it, as a higher minimum or a window too short to hold five does."""
    entries = seeding.seed(admin_engine, [*history(pair, 279), *burst(pair)])
    with app_engine.connect() as conn:
        starting = engine.load_params(conn, RULE)
    stricter = dataclasses.replace(starting, **change)
    assert found(app_engine, RULE, entries[-1], stricter) == set()


def test_the_length_of_the_history_is_a_threshold(
    admin_engine: Engine, app_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    """The same 40 payouts are nothing over a week and a busy day over one day."""
    entries = seeding.seed(admin_engine, [*history(pair, 40), *burst(pair)])
    fifth = entries[-1]
    one_day = engine.VelocitySpikeParams(HOUR, 24 * HOUR, 5, 3.0)
    assert found(app_engine, RULE, fifth) == {(fifth, None)}
    assert found(app_engine, RULE, fifth, one_day) == set()


def test_while_old_history_is_uncommitted_the_rule_can_only_flag_more(
    admin_engine: Engine, app_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    """A baseline that is not all there yet is smaller. That adds a flag; it can never
    hide one."""
    entries = seeding.seed(admin_engine, [*history(pair, 279), *burst(pair)])
    fifth = entries[-1]
    with seeding.seeding(admin_engine) as conn:
        seeding.plant(conn, [one_at(pair, at(-600_000))])  # the 280th, not committed yet
        assert found(app_engine, RULE, fifth) == {(fifth, None)}
    assert found(app_engine, RULE, fifth) == set()


def test_any_order_of_evaluation_gives_the_same_flags(
    admin_engine: Engine, app_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    entries = seeding.seed(admin_engine, burst(pair, (0, 100, 200, 300, 400, 500, 600)))
    results = flags_in_any_order(app_engine, RULE, entries)
    assert results == [{(entry, None) for entry in entries[4:]}] * len(results)


# --- cost: counted once per candidate window, a burst or a long history would grow with
# the square of the payouts, until the statement timeout ended the evaluation ----------


def spaced(pair: tuple[UUID, UUID], count: int, seconds_apart: float) -> list[seeding.Payout]:
    return [
        seeding.Payout(*pair, at(n * seconds_apart), amount_minor=100 + n % 89, counterparty="x")
        for n in range(count)
    ]


def test_a_burst_is_evaluated_well_within_the_timeout(
    admin_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    """5,000 payouts in 50 minutes. The first is in every window of the burst."""
    with seeding.rolled_back(admin_engine) as conn:
        entries = seeding.plant(conn, spaced(pair, 5_000, 0.6))
        flagged = found_in_a_hurry(conn, RULE, entries[0])
    assert flagged == {(entry, None) for entry in entries[4:]}


def test_a_long_busy_history_is_evaluated_well_within_the_timeout(
    admin_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    """Ten payouts a minute for three and a half days, every one of them in history.
    The payout an hour before the newest is in 600 windows."""
    with seeding.rolled_back(admin_engine) as conn:
        entries = seeding.plant(conn, spaced(pair, 50_000, 6))
        flagged = found_in_a_hurry(conn, RULE, entries[-600])
    assert flagged == set()


# --- commit order: really posted, so that posted_at is when each transaction started --


def commit_last_what_started_first(
    app_engine: Engine, pair: tuple[UUID, UUID]
) -> tuple[list[UUID], list[set[tuple[UUID, UUID | None]]]]:
    """Start the first of five payouts. Commit the other four and ask about each. Only
    then commit the first. Returns the entries, first to last, and what was found while
    the first was unseen."""
    payments = [
        accepted_payout(app_engine, *pair, amount=100 + n, counterparty=f"cp-{n}") for n in range(5)
    ]
    entries: list[UUID] = []
    seen_early = []
    with app_engine.connect() as slow:
        slow.execute(text("SELECT pg_sleep(0.01)"))  # the first transaction starts here
        entries.append(post_in(slow, payments[0], *pair, 100))
        for n, payment in enumerate(payments[1:], start=1):
            with app_engine.begin() as fast:
                entries.append(post_in(fast, payment, *pair, 100 + n))
            seen_early.append(found(app_engine, RULE, entries[-1]))
        slow.commit()
    return entries, seen_early


def test_the_spike_is_found_when_its_first_payout_commits_last(
    app_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    entries, seen_early = commit_last_what_started_first(app_engine, pair)
    assert seen_early == [set()] * 4
    assert found(app_engine, RULE, entries[0]) == {(entries[4], None)}


FORWARD = "c.posted_at <= s.posted_at + make_interval(secs => CAST(:window_seconds AS integer))"


def test_without_the_forward_search_that_spike_is_missed(
    app_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    statement = engine.rule_sql(RULE)
    assert statement.count(FORWARD) == 1
    broken = statement.replace(FORWARD, "c.posted_at <= s.posted_at")
    # The four were asked about while the first was unseen. The first is the only
    # evaluation left, and the window that is full ends after it.
    entries, _ = commit_last_what_started_first(app_engine, pair)
    assert found_by_sql(app_engine, RULE, broken, entries[0]) == set()
