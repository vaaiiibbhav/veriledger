"""Money as integer minor units plus an ISO-style currency code. Never floats."""

import re
from dataclasses import dataclass

MAX_MINOR = 2**63 - 1  # PostgreSQL BIGINT
# The most one journal line or payment may carry (10 billion in a two-decimal currency).
# A balance can then leave BIGINT's range only after more than nine million of them.
MAX_AMOUNT_MINOR = 10**12


@dataclass(frozen=True)
class Money:
    amount_minor: int
    currency: str

    def __post_init__(self) -> None:
        # type() rather than isinstance(): bool is a subclass of int.
        if type(self.amount_minor) is not int:
            raise TypeError("amount_minor must be an int (minor units)")
        if not -MAX_MINOR - 1 <= self.amount_minor <= MAX_MINOR:
            raise ValueError("amount_minor does not fit in BIGINT")
        if not re.fullmatch(r"[A-Z]{3}", self.currency):
            raise ValueError("currency must be three uppercase letters")

    def _same_currency(self, other: "Money") -> None:
        if self.currency != other.currency:
            raise ValueError(f"currency mismatch: {self.currency} and {other.currency}")

    def __add__(self, other: "Money") -> "Money":
        self._same_currency(other)
        return Money(self.amount_minor + other.amount_minor, self.currency)

    def __sub__(self, other: "Money") -> "Money":
        self._same_currency(other)
        return Money(self.amount_minor - other.amount_minor, self.currency)

    def __neg__(self) -> "Money":
        return Money(-self.amount_minor, self.currency)
