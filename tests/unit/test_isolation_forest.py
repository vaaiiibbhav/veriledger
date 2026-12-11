"""The model's arithmetic, without a database: the range of its scores, its pinned seed
and what its threshold means."""

import random

import pytest

from veriledger.risk import model


def rows(count: int, seed: int = 7) -> list[list[float]]:
    chance = random.Random(seed)  # noqa: S311  (test data, not a secret)
    return [[chance.gauss(0, 1) for _ in model.FEATURES] for _ in range(count)]


EXTREMES = [
    [0.0] * len(model.FEATURES),
    [1e18] * len(model.FEATURES),
    [-1e18] * len(model.FEATURES),
]


def test_scores_lie_in_zero_to_one_and_stranger_rows_score_higher() -> None:
    forest, _ = model.fit(rows(1000))
    scores = model.scores_of(forest, [*rows(200, seed=8), *EXTREMES])
    assert all(0 < score <= 1 for score in scores)
    ordinary, strange = model.scores_of(forest, [EXTREMES[0], EXTREMES[1]])
    assert strange > ordinary


def test_the_same_rows_give_the_same_model_every_time() -> None:
    probes = rows(50, seed=9)
    first, first_threshold = model.fit(rows(1000))
    second, second_threshold = model.fit(rows(1000))
    assert model.scores_of(first, probes) == model.scores_of(second, probes)
    assert first_threshold == second_threshold


def test_without_the_pinned_seed_the_scores_would_differ(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(model, "SEED", None)
    probes = rows(50, seed=9)
    first, _ = model.fit(rows(1000))
    second, _ = model.fit(rows(1000))
    assert model.scores_of(first, probes) != model.scores_of(second, probes)


def test_about_one_in_a_hundred_of_the_training_rows_is_above_the_threshold() -> None:
    training = rows(2000)
    forest, threshold = model.fit(training)
    above = sum(score > threshold for score in model.scores_of(forest, training))
    assert 1 <= above <= 20


def test_identical_rows_put_nothing_above_the_threshold() -> None:
    """Every score is then the threshold, so "above" must mean strictly above."""
    training = [[1.0] * len(model.FEATURES)] * 300
    forest, threshold = model.fit(training)
    assert not any(score > threshold for score in model.scores_of(forest, training))
