import dataclasses

import pytest

from veriledger.ledger.money import MAX_MINOR, Money


@pytest.mark.parametrize("amount", [1.0, 1.5, True, "100", None])
def test_amount_must_be_a_plain_int(amount: object) -> None:
    with pytest.raises(TypeError):
        Money(amount, "INR")  # type: ignore[arg-type]


@pytest.mark.parametrize("amount", [MAX_MINOR + 1, -MAX_MINOR - 2])
def test_amount_must_fit_in_bigint(amount: int) -> None:
    with pytest.raises(ValueError, match="BIGINT"):
        Money(amount, "INR")


@pytest.mark.parametrize("currency", ["inr", "IN", "RUPEE", "I1R", "", "INR\n"])
def test_currency_must_be_three_uppercase_letters(currency: str) -> None:
    with pytest.raises(ValueError, match="currency"):
        Money(1, currency)


def test_same_currency_arithmetic_is_exact() -> None:
    assert Money(10, "INR") + Money(20, "INR") == Money(30, "INR")
    assert Money(10, "INR") - Money(25, "INR") == Money(-15, "INR")
    assert -Money(7, "INR") == Money(-7, "INR")


def test_cross_currency_arithmetic_is_refused() -> None:
    with pytest.raises(ValueError, match="currency"):
        Money(1, "INR") + Money(1, "USD")
    with pytest.raises(ValueError, match="currency"):
        Money(1, "INR") - Money(1, "USD")


def test_money_is_immutable() -> None:
    with pytest.raises(dataclasses.FrozenInstanceError):
        Money(1, "INR").amount_minor = 2  # type: ignore[misc]
