"""The Isolation Forest against the ledger: its features, what it trains on, its cold
start and what a flag of its records."""

import itertools
import logging
import math
from collections.abc import Iterator, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
import seeding
from risk_helpers import accounts
from sqlalchemy import URL, Engine, create_engine, text

from veriledger.risk import model

Pair = tuple[UUID, UUID]
DAY = datetime(2026, 3, 2, tzinfo=UTC)
MONTH_SECONDS = 30 * 24 * 3600
# The model trains on every INR payout in a stretch of time, so each training test gets
# a stretch of the past that no other test writes into.
_YEARS = itertools.count(1980)


def quiet_month() -> datetime:
    """The end of a month with nothing in it yet."""
    return datetime(next(_YEARS), 1, 31, tzinfo=UTC)


def clock(hour: int, minute: int = 0) -> datetime:
    return DAY.replace(hour=hour, minute=minute)


def paid(pair: Pair, when: datetime, amount: int = 1000, payee: str = "cp-0") -> seeding.Payout:
    return seeding.Payout(*pair, when, amount_minor=amount, counterparty=payee)


def ordinary(pair: Pair, until: datetime, count: int) -> list[seeding.Payout]:
    """Unremarkable payouts, two hours apart, the last of them two hours before `until`."""
    return [
        paid(
            pair,
            until - timedelta(hours=2 * (count - n)),
            900 + n * 37 % 200,
            f"cp-{n % 5}",
        )
        for n in range(count)
    ]


def features(app_engine: Engine, entry: UUID) -> dict[str, float] | None:
    with app_engine.connect() as conn:
        row = model.features_of(conn, entry)
    return None if row is None else dict(zip(model.FEATURES, row.features, strict=True))


def hour_of(hours: float) -> dict[str, float]:
    turn = 2 * math.pi * hours / 24
    return {"hour_sin": math.sin(turn), "hour_cos": math.cos(turn)}


# --- features ------------------------------------------------------------------------


def test_a_first_payout_has_finite_features_with_nothing_to_compare_against(
    app_engine: Engine, admin_engine: Engine
) -> None:
    [entry] = seeding.seed(admin_engine, [paid(accounts(app_engine), clock(10), 100)])
    assert features(app_engine, entry) == pytest.approx(
        {
            "log_amount": math.log(100),
            "amount_z_score": 0,
            **hour_of(10),
            "payouts_last_hour": 0,
            "payouts_last_day": 0,
            "log_seconds_since_previous": math.log1p(MONTH_SECONDS),
            "new_counterparty": 1,
        }
    )


def test_features_describe_a_payout_against_the_accounts_earlier_ones(
    app_engine: Engine, admin_engine: Engine
) -> None:
    pair = accounts(app_engine)
    history = [paid(pair, clock(10), 100, "a"), paid(pair, clock(10, 30), 300, "b")]
    *_, third = seeding.seed(admin_engine, [*history, paid(pair, clock(11, 15), 400, "a")])
    assert features(app_engine, third) == pytest.approx(
        {
            "log_amount": math.log(400),
            # The earlier two average 200, with a sample deviation of 100 * sqrt(2).
            "amount_z_score": math.sqrt(2),
            **hour_of(11.25),
            "payouts_last_hour": 1,  # 10:30, and not 10:00
            "payouts_last_day": 2,
            "log_seconds_since_previous": math.log1p(45 * 60),
            "new_counterparty": 0,
        }
    )


def test_amounts_that_never_varied_give_no_z_score_rather_than_dividing_by_zero(
    app_engine: Engine, admin_engine: Engine
) -> None:
    pair = accounts(app_engine)
    same = [paid(pair, clock(8), 500), paid(pair, clock(9), 500)]
    *_, third = seeding.seed(admin_engine, [*same, paid(pair, clock(10), 90_000)])
    found = features(app_engine, third)
    assert found is not None
    assert found["amount_z_score"] == 0


def test_the_counts_include_a_payout_exactly_an_hour_or_a_day_before(
    app_engine: Engine, admin_engine: Engine
) -> None:
    pair = accounts(app_engine)
    earlier = [paid(pair, clock(10) - timedelta(days=1)), paid(pair, clock(9))]
    *_, subject = seeding.seed(admin_engine, [*earlier, paid(pair, clock(10))])
    found = features(app_engine, subject)
    assert found is not None
    assert (found["payouts_last_hour"], found["payouts_last_day"]) == (1, 2)


def test_later_payouts_change_nothing_about_an_earlier_one(
    app_engine: Engine, admin_engine: Engine
) -> None:
    pair = accounts(app_engine)
    [_, subject] = seeding.seed(admin_engine, [paid(pair, clock(9)), paid(pair, clock(10))])
    before = features(app_engine, subject)
    seeding.seed(admin_engine, [paid(pair, clock(10, 5), 10**9, "new"), paid(pair, clock(11))])
    assert features(app_engine, subject) == before


def test_only_the_same_accounts_inr_payouts_count_as_history(
    app_engine: Engine, admin_engine: Engine
) -> None:
    pair = accounts(app_engine)
    payment = seeding.Payout(*pair, clock(9, 10), kind="PAYMENT")
    elsewhere = paid(accounts(app_engine), clock(9, 20))
    dollars = seeding.Payout(*accounts(app_engine, "USD"), clock(9, 25), currency="USD")
    entries = seeding.seed(
        admin_engine, [paid(pair, clock(9)), payment, elsewhere, dollars, paid(pair, clock(10))]
    )
    found = features(app_engine, entries[-1])
    assert found is not None
    assert (found["payouts_last_day"], found["new_counterparty"]) == (1, 0)


@pytest.mark.parametrize("reversed_at", [clock(9, 30), clock(11)], ids=["before", "after"])
def test_a_reversal_changes_no_payouts_features(
    app_engine: Engine, admin_engine: Engine, reversed_at: datetime
) -> None:
    """A payout counts in later payouts' features as it was posted, reversed or not. A
    reversal posted after a payout must not change that payout's features, or training,
    which runs later, would see what scoring could not have; one posted before is kept
    the same way, so that one rule covers both."""
    pair = accounts(app_engine)
    [first, subject] = seeding.seed(admin_engine, [paid(pair, clock(9)), paid(pair, clock(10))])
    before = features(app_engine, subject)
    with seeding.seeding(admin_engine) as conn:
        reversal = seeding.reverse(conn, first, reversed_at)
    after = features(app_engine, subject)
    assert before is not None
    assert (before["payouts_last_hour"], before["new_counterparty"]) == (1, 0)
    assert after == before
    assert features(app_engine, first) is not None  # a reversed payout is still one
    assert features(app_engine, reversal) is None


def test_a_reversal_is_not_a_payout_of_the_account_it_debits(
    app_engine: Engine, admin_engine: Engine
) -> None:
    """Reversing a payout debits the account that received it."""
    wallet, sink = accounts(app_engine)
    with seeding.seeding(admin_engine) as conn:
        [payout] = seeding.plant(conn, [paid((wallet, sink), clock(9))])
        seeding.reverse(conn, payout, clock(9, 30))
        [from_the_sink] = seeding.plant(conn, [paid((sink, wallet), clock(10))])
    found = features(app_engine, from_the_sink)
    assert found is not None
    assert (found["payouts_last_hour"], found["new_counterparty"]) == (0, 1)


def test_a_payment_and_another_currency_have_no_features(
    app_engine: Engine, admin_engine: Engine
) -> None:
    pair = accounts(app_engine)
    dollars = seeding.Payout(*accounts(app_engine, "USD"), clock(9), currency="USD")
    entries = seeding.seed(admin_engine, [seeding.Payout(*pair, clock(8), kind="PAYMENT"), dollars])
    assert [features(app_engine, entry) for entry in entries] == [None] * 2
    assert features(app_engine, UUID(int=0)) is None


def test_history_reaches_back_30_days_and_no_further(
    app_engine: Engine, admin_engine: Engine
) -> None:
    """Every feature looks back a fixed span, so a payout's features never depend on
    how much older history the account has, or on how much of it was read."""
    pair = accounts(app_engine)
    subject_at = clock(10)
    planted = [
        paid(pair, subject_at - timedelta(days=30, microseconds=1), 10_000, "b"),  # too old
        paid(pair, subject_at - timedelta(days=30), 100, "a"),  # the oldest that counts
        paid(pair, subject_at - timedelta(days=1), 300, "c"),
        paid(pair, subject_at, 400, "b"),
    ]
    *_, subject = seeding.seed(admin_engine, planted)
    assert features(app_engine, subject) == pytest.approx(
        {
            "log_amount": math.log(400),
            # 100 and 300 average 200, with a sample deviation of 100 * sqrt(2).
            "amount_z_score": math.sqrt(2),
            **hour_of(10),
            "payouts_last_hour": 0,
            "payouts_last_day": 1,  # exactly a day before counts
            "log_seconds_since_previous": math.log1p(24 * 3600),
            "new_counterparty": 1,  # "b" was paid, but more than 30 days before
        }
    )


def test_payouts_at_the_same_instant_are_not_each_others_history(
    app_engine: Engine, admin_engine: Engine
) -> None:
    pair = accounts(app_engine)
    together = [paid(pair, clock(10), 100, "a"), paid(pair, clock(10), 300, "a")]
    entries = seeding.seed(admin_engine, together)
    found = [features(app_engine, entry) for entry in entries]
    assert [(f["payouts_last_hour"], f["new_counterparty"]) for f in found if f] == [(0, 1)] * 2


def test_the_hour_of_day_is_read_in_utc_whatever_the_session_says(
    app_engine: Engine, admin_engine: Engine
) -> None:
    [entry] = seeding.seed(admin_engine, [paid(accounts(app_engine), clock(10))])
    with app_engine.connect() as conn:
        conn.execute(text("SET LOCAL TIME ZONE 'Asia/Kolkata'"))
        row = model.features_of(conn, entry)
    assert row is not None
    assert row.features[2:4] == pytest.approx(list(hour_of(10).values()))


# --- cost --------------------------------------------------------------------------------


@pytest.fixture
def impatient_engine(app_test_url: URL) -> Iterator[Engine]:
    """The app role with a 1.5 s statement timeout, where the real one is 10 s, and the
    least working memory PostgreSQL allows: a plan whose cost depends on what fits in
    memory then shows it on small data."""
    options = "-c statement_timeout=1500 -c work_mem=64kB"
    engine = create_engine(app_test_url, connect_args={"options": options})
    yield engine
    engine.dispose()


def analyze(admin_engine: Engine) -> None:
    """A bulk load leaves the planner's statistics behind; autovacuum would catch up."""
    with admin_engine.begin() as conn:
        conn.execute(text("ANALYZE journal_entry, journal_line, payment_transaction"))


BUSY = 20_000


def test_a_busy_account_is_trained_on_and_scored_well_within_the_timeout(
    impatient_engine: Engine, app_engine: Engine, admin_engine: Engine
) -> None:
    """One payout every 3 seconds for 17 hours. A frame that is rebuilt for every row
    costs time in proportion to the square of that: several seconds here."""
    until, pair = quiet_month(), accounts(app_engine)
    start = until - timedelta(seconds=3 * BUSY)
    busy = [
        paid(pair, start + timedelta(seconds=3 * n), 900 + n % 97, f"cp-{n % 7}")
        for n in range(BUSY)
    ]
    entries = seeding.seed(admin_engine, busy)
    analyze(admin_engine)
    fitted = model.train(impatient_engine, until=until)
    assert fitted is not None
    assert fitted.rows == BUSY
    with impatient_engine.connect() as conn:
        assert model.features_of(conn, entries[-1]) is not None


def test_training_reads_only_what_its_payouts_can_look_back_on(
    app_engine: Engine, admin_engine: Engine
) -> None:
    """History older than the training window plus the lookback is never read, so it
    costs nothing however much of it there is."""
    until, pair = quiet_month(), accounts(app_engine)
    oldest_needed = until - model.TRAINING_WINDOW - model.FEATURE_LOOKBACK
    edge = [paid(pair, oldest_needed), paid(pair, oldest_needed - timedelta(microseconds=1))]
    too_old = [paid(pair, oldest_needed - timedelta(days=1 + n)) for n in range(200)]
    seeding.seed(admin_engine, [*too_old, *edge, *ordinary(pair, until, 50)])
    with app_engine.connect() as conn:
        read = model.training_payouts(conn, until=until)
    assert len(read) == 51  # the 50, and the one exactly at the edge


def test_no_connection_is_held_while_the_model_fits(
    app_engine: Engine, admin_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fitting is slow and needs no database. A connection held open meanwhile would sit
    idle in its transaction, where the server's 15 s limit could end it."""
    until, pair = quiet_month(), accounts(app_engine)
    seeding.seed(admin_engine, ordinary(pair, until, 300))
    held: list[int] = []
    real_fit = model.fit

    def fit(matrix: Sequence[Sequence[float]]) -> tuple[Any, float]:
        held.append(app_engine.pool.checkedout())  # type: ignore[attr-defined]
        return real_fit(matrix)

    monkeypatch.setattr(model, "fit", fit)
    assert model.train(app_engine, until=until) is not None
    assert held == [0]


# --- training and the cold start -----------------------------------------------------


def trained(app_engine: Engine, until: datetime) -> model.FittedModel | None:
    return model.train(app_engine, until=until)


def test_with_nothing_to_learn_from_the_model_stays_off(
    app_engine: Engine, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO):
        assert trained(app_engine, quiet_month()) is None
    assert "the model stays off: 0 payouts to train on, needs 256" in caplog.text
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


def test_the_model_stays_off_below_256_payouts_and_starts_at_256(
    app_engine: Engine, admin_engine: Engine
) -> None:
    until, pair = quiet_month(), accounts(app_engine)
    seeding.seed(admin_engine, ordinary(pair, until, 255))
    assert trained(app_engine, until) is None
    seeding.seed(admin_engine, [paid(pair, until - timedelta(hours=1))])
    fitted = trained(app_engine, until)
    assert fitted is not None
    assert fitted.rows == 256


def test_training_looks_at_the_30_days_before_it_and_no_further(
    app_engine: Engine, admin_engine: Engine
) -> None:
    until, pair = quiet_month(), accounts(app_engine)
    inside = ordinary(pair, until, 300)
    too_old = paid(pair, until - timedelta(days=30, microseconds=1))
    too_new = paid(pair, until + timedelta(microseconds=1))
    seeding.seed(admin_engine, [*inside, too_old, too_new])
    fitted = trained(app_engine, until)
    assert fitted is not None
    assert (fitted.rows, fitted.trained_from, fitted.trained_to) == (
        300,
        inside[0].posted_at,
        inside[-1].posted_at,
    )


def test_past_the_cap_the_latest_payouts_are_the_ones_kept(
    app_engine: Engine, admin_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(model, "MAX_TRAINING_ROWS", 260)
    until = quiet_month()
    planted = ordinary(accounts(app_engine), until, 300)
    seeding.seed(admin_engine, planted)
    fitted = trained(app_engine, until)
    assert fitted is not None
    assert (fitted.rows, fitted.trained_from) == (260, planted[40].posted_at)


# --- flags ----------------------------------------------------------------------------


@pytest.fixture
def fitted_and_pair(
    app_engine: Engine, admin_engine: Engine
) -> tuple[model.FittedModel, Pair, datetime]:
    until, pair = quiet_month(), accounts(app_engine)
    seeding.seed(admin_engine, ordinary(pair, until, 300))
    fitted = trained(app_engine, until)
    assert fitted is not None
    return fitted, pair, until


def unusual(pair: Pair, until: datetime) -> seeding.Payout:
    return paid(pair, until + timedelta(seconds=5, hours=3), 5_000_000, "never seen")


MODEL_FLAGS = text(
    "SELECT source, rule_code, anomaly_score, evidence FROM reconciliation_anomalies "
    "WHERE entry_id = :id"
)


def flag(app_engine: Engine, fitted: model.FittedModel, entry: UUID) -> bool:
    with app_engine.begin() as conn:
        return model.flag_if_unusual(conn, fitted, entry)


def flags_of(app_engine: Engine, entry: UUID) -> list[Any]:
    with app_engine.connect() as conn:
        return list(conn.execute(MODEL_FLAGS, {"id": entry}))


# How a flag is raised is tested with the threshold set by hand. How good the model is at
# choosing is not measured (ADR-0006), so no test here depends on it.


def score_of(app_engine: Engine, fitted: model.FittedModel, entry: UUID) -> float:
    with app_engine.connect() as conn:
        row = model.features_of(conn, entry)
    assert row is not None
    [score] = model.scores_of(fitted.forest, [row.features])
    return score


def test_a_payout_that_scores_above_the_threshold_is_flagged_with_what_produced_its_score(
    app_engine: Engine,
    admin_engine: Engine,
    fitted_and_pair: tuple[model.FittedModel, Pair, datetime],
) -> None:
    fitted, pair, until = fitted_and_pair
    [entry] = seeding.seed(admin_engine, [unusual(pair, until)])
    score = score_of(app_engine, fitted, entry)
    below_it = replace(fitted, threshold=score - 1e-9)
    assert flag(app_engine, below_it, entry) is True
    [recorded] = flags_of(app_engine, entry)
    assert (recorded.source, recorded.rule_code, recorded.anomaly_score) == ("MODEL", None, score)
    evidence = recorded.evidence
    assert evidence["score"] == score
    assert set(evidence["features"]) == set(model.FEATURES)
    assert (evidence["threshold"], evidence["training_rows"]) == (below_it.threshold, 300)
    assert evidence["seed"] == model.SEED
    assert evidence["features_version"] == model.FEATURES_VERSION
    assert datetime.fromisoformat(evidence["trained_from"]) == fitted.trained_from
    assert datetime.fromisoformat(evidence["trained_to"]) == fitted.trained_to
    assert set(evidence["versions"]) == {"scikit-learn", "numpy", "scipy"}


def test_a_score_equal_to_the_threshold_is_not_flagged(
    app_engine: Engine,
    admin_engine: Engine,
    fitted_and_pair: tuple[model.FittedModel, Pair, datetime],
) -> None:
    fitted, pair, until = fitted_and_pair
    [entry] = seeding.seed(admin_engine, [unusual(pair, until)])
    at_it = replace(fitted, threshold=score_of(app_engine, fitted, entry))
    assert flag(app_engine, at_it, entry) is False
    assert flags_of(app_engine, entry) == []


def test_with_its_own_threshold_the_model_flags_its_most_unusual_training_payout(
    app_engine: Engine, admin_engine: Engine
) -> None:
    until, pair = quiet_month(), accounts(app_engine)
    entries = seeding.seed(admin_engine, ordinary(pair, until, 300))
    fitted = trained(app_engine, until)
    assert fitted is not None
    highest = max(entries, key=lambda entry: score_of(app_engine, fitted, entry))
    assert flag(app_engine, fitted, highest) is True


def test_an_amount_far_beyond_the_training_range_scores_no_higher_than_one_just_beyond(
    app_engine: Engine,
    admin_engine: Engine,
    fitted_and_pair: tuple[model.FittedModel, Pair, datetime],
) -> None:
    """A limit of the method, not a wish: every split lies inside the training range, so
    all values past an end of it take the same path."""
    fitted, _, until = fitted_and_pair
    scores = []
    for amount in (5_000, 5_000_000_000):
        pair = accounts(app_engine)
        history = [paid(pair, until - timedelta(hours=h), a) for h, a in ((4, 900), (2, 1100))]
        *_, entry = seeding.seed(admin_engine, [*history, paid(pair, until, amount)])
        scores.append(score_of(app_engine, fitted, entry))
    assert scores[0] == scores[1]


def test_an_unremarkable_payout_is_not_flagged(
    app_engine: Engine,
    admin_engine: Engine,
    fitted_and_pair: tuple[model.FittedModel, Pair, datetime],
) -> None:
    fitted, pair, until = fitted_and_pair
    [entry] = seeding.seed(admin_engine, [paid(pair, until, 1000, "cp-0")])
    assert flag(app_engine, fitted, entry) is False
    assert flags_of(app_engine, entry) == []


def test_scoring_the_same_payout_again_adds_no_second_flag(
    app_engine: Engine,
    admin_engine: Engine,
    fitted_and_pair: tuple[model.FittedModel, Pair, datetime],
) -> None:
    fitted, pair, until = fitted_and_pair
    [entry] = seeding.seed(admin_engine, [unusual(pair, until)])
    flags_everything = replace(fitted, threshold=0.0)
    assert [flag(app_engine, flags_everything, entry) for _ in range(2)] == [True, False]
    assert len(flags_of(app_engine, entry)) == 1


def test_a_payout_outside_the_population_is_not_scored(
    app_engine: Engine,
    admin_engine: Engine,
    fitted_and_pair: tuple[model.FittedModel, Pair, datetime],
) -> None:
    fitted, _, until = fitted_and_pair
    dollars = seeding.Payout(
        *accounts(app_engine, "USD"), until, amount_minor=10**12, currency="USD"
    )
    [entry] = seeding.seed(admin_engine, [dollars])
    assert flag(app_engine, replace(fitted, threshold=0.0), entry) is False


def test_the_same_ledger_gives_the_same_model_and_the_same_score(
    app_engine: Engine,
    admin_engine: Engine,
    fitted_and_pair: tuple[model.FittedModel, Pair, datetime],
) -> None:
    first, pair, until = fitted_and_pair
    [entry] = seeding.seed(admin_engine, [unusual(pair, until)])
    second = trained(app_engine, until)
    assert second is not None
    assert second.threshold == first.threshold
    with app_engine.connect() as conn:
        row = model.features_of(conn, entry)
    assert row is not None
    assert model.scores_of(first.forest, [row.features]) == model.scores_of(
        second.forest, [row.features]
    )
