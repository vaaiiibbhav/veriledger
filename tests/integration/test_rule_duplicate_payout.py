"""DUPLICATE_PAYOUT: two payouts from one account, to one counterparty, for the same amount
in the same currency, within the window. The later one is flagged."""

import dataclasses
import itertools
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

RULE = RuleCode.DUPLICATE_PAYOUT


@pytest.fixture
def pair(app_engine: Engine) -> tuple[UUID, UUID]:
    return accounts(app_engine)


def twin(pair: tuple[UUID, UUID], seconds: float) -> seeding.Payout:
    return seeding.Payout(*pair, at(seconds), amount_minor=500, counterparty="cp-1")


def test_the_later_payout_of_a_pair_is_flagged_whichever_is_asked_about(
    admin_engine: Engine, app_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    first, second = seeding.seed(admin_engine, [twin(pair, 0), twin(pair, 300)])
    assert found(app_engine, RULE, second) == {(second, first)}
    assert found(app_engine, RULE, first) == {(second, first)}


def test_the_evidence_names_what_a_reviewer_needs(
    admin_engine: Engine, app_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    _, second = seeding.seed(admin_engine, [twin(pair, 0), twin(pair, 300)])
    with app_engine.connect() as conn:
        [match] = engine.matches(conn, RULE, engine.load_params(conn, RULE), second)
    assert match.evidence == {
        "debit_account_id": str(pair[0]),
        "counterparty_ref": "cp-1",
        "currency": "INR",
        "amount_minor": 500,
        "posted_at": match.evidence["posted_at"],
        "related_posted_at": match.evidence["related_posted_at"],
        "seconds_apart": 300,
    }


@pytest.mark.parametrize(
    ("second", "change"),
    [
        ("one minor unit more", {"amount_minor": 501}),
        ("another counterparty", {"counterparty": "cp-2"}),
        ("a payment, not a payout", {"kind": "PAYMENT"}),
        ("a transfer", {"kind": "TRANSFER"}),
        ("just after the window", {"posted_at": at(600) + timedelta(microseconds=1)}),
    ],
)
def test_a_near_miss_is_not_flagged(
    admin_engine: Engine,
    app_engine: Engine,
    pair: tuple[UUID, UUID],
    second: str,
    change: dict[str, Any],
) -> None:
    near = dataclasses.replace(twin(pair, 300), **change)
    entries = seeding.seed(admin_engine, [twin(pair, 0), near])
    assert [found(app_engine, RULE, entry) for entry in entries] == [set(), set()]


def test_a_payment_followed_by_a_payout_is_not_a_repeat(
    admin_engine: Engine, app_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    earlier = dataclasses.replace(twin(pair, 0), kind="PAYMENT")
    entries = seeding.seed(admin_engine, [earlier, twin(pair, 300)])
    assert [found(app_engine, RULE, entry) for entry in entries] == [set(), set()]


@pytest.mark.parametrize("currency", ["INR", "USD"], ids=["another account", "another currency"])
def test_the_same_payout_from_another_account_is_not_a_repeat(
    admin_engine: Engine, app_engine: Engine, pair: tuple[UUID, UUID], currency: str
) -> None:
    """An account has one currency, so another currency is always another account."""
    elsewhere = dataclasses.replace(twin(accounts(app_engine, currency), 300), currency=currency)
    entries = seeding.seed(admin_engine, [twin(pair, 0), elsewhere])
    assert [found(app_engine, RULE, entry) for entry in entries] == [set(), set()]


def test_exactly_the_window_apart_still_counts(
    admin_engine: Engine, app_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    first, second = seeding.seed(admin_engine, [twin(pair, 0), twin(pair, 600)])
    assert found(app_engine, RULE, first) == {(second, first)}
    assert found(app_engine, RULE, second) == {(second, first)}


def test_the_window_is_a_threshold_not_part_of_the_query(
    admin_engine: Engine, app_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    _, second = seeding.seed(admin_engine, [twin(pair, 0), twin(pair, 300)])
    narrow = engine.DuplicatePayoutParams(window_seconds=299)
    assert found(app_engine, RULE, second, narrow) == set()


@pytest.mark.parametrize("reversed_one", [0, 1], ids=["the first", "the second"])
def test_a_reversed_payout_and_its_reversal_are_ignored(
    admin_engine: Engine, app_engine: Engine, pair: tuple[UUID, UUID], reversed_one: int
) -> None:
    with seeding.seeding(admin_engine) as conn:
        entries = seeding.plant(conn, [twin(pair, 0), twin(pair, 300)])
        reversal = seeding.reverse(conn, entries[reversed_one], at(400))
    assert [found(app_engine, RULE, entry) for entry in [*entries, reversal]] == [set()] * 3


def test_two_reversals_are_not_a_repeat_on_the_account_they_debit(
    admin_engine: Engine, app_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    with seeding.seeding(admin_engine) as conn:
        entries = seeding.plant(conn, [twin(pair, 0), twin(pair, 300)])
        reversals = [seeding.reverse(conn, entry, at(400)) for entry in entries]
    assert [found(app_engine, RULE, r) for r in reversals] == [set()] * 2


def test_money_coming_into_the_account_does_not_repeat_a_payout_from_it(
    admin_engine: Engine, app_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    wallet, sink = pair
    inward = dataclasses.replace(twin(pair, 300), debit_account=sink, credit_account=wallet)
    entries = seeding.seed(admin_engine, [twin(pair, 0), inward])
    assert [found(app_engine, RULE, entry) for entry in entries] == [set()] * 2


def test_each_repeat_is_flagged_against_the_one_just_before_it(
    admin_engine: Engine, app_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    a, b, c = seeding.seed(admin_engine, [twin(pair, 0), twin(pair, 100), twin(pair, 200)])
    assert found(app_engine, RULE, a) == {(b, a), (c, b)}


def test_two_payouts_at_one_instant_flag_exactly_one(
    admin_engine: Engine, app_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    one, other = seeding.seed(admin_engine, [twin(pair, 0), twin(pair, 0)])
    first, second = sorted([one, other])
    assert found(app_engine, RULE, one) | found(app_engine, RULE, other) == {(second, first)}


def test_any_order_of_evaluation_gives_the_same_flags(
    admin_engine: Engine, app_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    entries = seeding.seed(admin_engine, [twin(pair, s) for s in (0, 100, 200, 900, 1000)])
    results = flags_in_any_order(app_engine, RULE, entries)
    expected = {(entries[1], entries[0]), (entries[2], entries[1]), (entries[4], entries[3])}
    assert results == [expected] * len(results)


def test_a_run_of_identical_payouts_is_evaluated_well_within_the_timeout(
    admin_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    """A fixed fee paid five times a second for 100 minutes. The payout 10 minutes
    before the newest can be the twin of each of the 3,000 after it, and each of those
    needs the payout just before it."""
    with seeding.rolled_back(admin_engine) as conn:
        entries = seeding.plant(conn, [twin(pair, 0.2 * n) for n in range(30_000)])
        last = entries[-3_001:]
        flagged = found_in_a_hurry(conn, RULE, last[1])
    assert flagged == {(later, earlier) for earlier, later in itertools.pairwise(last)}


# --- commit order: really posted, so that posted_at is when each transaction started --


def posted_at(app_engine: Engine, entry: UUID) -> datetime:
    with app_engine.connect() as conn:
        when: datetime = conn.execute(
            text("SELECT posted_at FROM journal_entry WHERE id = :id"), {"id": entry}
        ).scalar_one()
    return when


def commit_last_what_started_first(
    app_engine: Engine, pair: tuple[UUID, UUID]
) -> tuple[UUID, UUID, set[tuple[UUID, UUID | None]]]:
    """Start A, then B. Commit B and ask about it. Only then commit A. Returns A, B and
    what the rule said about B while A was unseen."""
    first = accepted_payout(app_engine, *pair)
    second = accepted_payout(app_engine, *pair)
    with app_engine.connect() as slow, app_engine.connect() as fast:
        slow.execute(text("SELECT pg_sleep(0.01)"))  # A's transaction starts here
        entry_a = post_in(slow, first, *pair)
        entry_b = post_in(fast, second, *pair)
        fast.commit()
        seen_early = found(app_engine, RULE, entry_b)
        slow.commit()
    assert posted_at(app_engine, entry_a) < posted_at(app_engine, entry_b)
    return entry_a, entry_b, seen_early


def test_the_pair_is_found_when_the_first_to_start_commits_last(
    app_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    a, b, seen_early = commit_last_what_started_first(app_engine, pair)
    assert seen_early == set()
    assert found(app_engine, RULE, a) == {(b, a)}


FORWARD = "c.posted_at <= s.posted_at + make_interval(secs => CAST(:window_seconds AS integer))"


def test_without_the_forward_search_that_pair_is_missed(
    app_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    statement = engine.rule_sql(RULE)
    assert statement.count(FORWARD) == 1
    broken = statement.replace(FORWARD, "c.posted_at <= s.posted_at")
    # B was asked about while A was unseen. A is the other evaluation, and B is after
    # it, so a search that only looks back misses the pair from both sides.
    a, _, _ = commit_last_what_started_first(app_engine, pair)
    assert found_by_sql(app_engine, RULE, broken, a) == set()


def test_an_entry_that_is_not_a_payout_matches_nothing(
    app_engine: Engine, admin_engine: Engine, pair: tuple[UUID, UUID]
) -> None:
    [entry] = seeding.seed(admin_engine, [dataclasses.replace(twin(pair, 0), kind="PAYMENT")])
    assert found(app_engine, RULE, entry) == set()
    assert found(app_engine, RULE, UUID(int=0)) == set()  # no such entry
