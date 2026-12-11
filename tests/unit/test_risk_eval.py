"""The evaluation's generator and arithmetic. What it measures is only as good as what it
plants, so what it plants is checked here, without asking any rule."""

from collections import Counter

import pytest
import risk_eval


def test_the_same_seed_plants_the_same_cases_and_another_seed_other_ones() -> None:
    assert risk_eval.generate(5) == risk_eval.generate(5)
    assert risk_eval.generate(5) != risk_eval.generate(6)


def test_every_kind_of_case_is_planted_as_often_as_the_mix_says() -> None:
    planted = Counter(case.kind for case in risk_eval.generate(5))
    assert planted == {kind: count for kind, (count, _) in risk_eval.MIX.items()}


def test_each_planted_repeat_repeats_an_earlier_payout_of_its_case() -> None:
    for case in risk_eval.generate(5):
        for index in case.repeats:
            later = case.payouts[index]
            assert any(
                (p.amount, p.counterparty) == (later.amount, later.counterparty)
                and p.offset < later.offset
                for p in case.payouts
            ), case.kind


def test_both_rules_have_positives_to_find_and_negatives_that_resemble_them() -> None:
    cases = risk_eval.generate(5)
    assert any(case.repeats for case in cases)
    assert any(case.spike for case in cases)
    resembling = {"amount one paisa off", "legitimate repeat order", "new merchant's first day"}
    assert resembling <= {case.kind for case in cases if not case.repeats and not case.spike}


@pytest.mark.parametrize(
    ("positives", "flagged", "expected"),
    [
        ({1, 2, 3}, {1, 2, 9}, (2, 1, 1, 0.6667, 0.6667)),
        ({1}, set(), (0, 0, 1, None, 0.0)),  # nothing flagged: precision is undefined
        (set(), {1}, (0, 1, 0, 0.0, None)),  # nothing to find: recall is undefined
    ],
)
def test_the_counts_and_ratios(
    positives: set[int], flagged: set[int], expected: tuple[object, ...]
) -> None:
    found = risk_eval.score(positives, flagged)
    assert tuple(found[k] for k in ("tp", "fp", "fn", "precision", "recall")) == expected
