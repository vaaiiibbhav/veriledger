import hashlib
from uuid import UUID

import pytest

from veriledger.ledger.models import Direction
from veriledger.ledger.money import Money
from veriledger.ledger.service import EntryRequest, LineSpec, credit, debit

A, B = UUID(int=1), UUID(int=2)
BASE_LINES = (debit(A, Money(100, "INR")), credit(B, Money(100, "INR")))


def request(**changes: object) -> EntryRequest:
    fields: dict[str, object] = {"actor": "ops", "description": "rent", "lines": BASE_LINES}
    return EntryRequest(**(fields | changes))  # type: ignore[arg-type]


def test_fingerprint_ignores_line_order() -> None:
    assert request().fingerprint() == request(lines=BASE_LINES[::-1]).fingerprint()


@pytest.mark.parametrize(
    "changes",
    [
        {"actor": "someone else"},
        {"description": "rent!"},
        {"reverses_entry_id": UUID(int=9)},
        {"lines": (debit(A, Money(101, "INR")), credit(B, Money(101, "INR")))},
        {"lines": (debit(A, Money(100, "USD")), credit(B, Money(100, "USD")))},
        {"lines": (credit(A, Money(100, "INR")), debit(B, Money(100, "INR")))},
        {"lines": BASE_LINES + BASE_LINES},
    ],
)
def test_fingerprint_changes_when_the_request_changes(changes: dict[str, object]) -> None:
    assert request().fingerprint() != request(**changes).fingerprint()


def test_fingerprint_is_stable_across_releases() -> None:
    """Stored fingerprints must keep matching: changing the encoding breaks replays."""
    encoding = (
        '{"actor":"ops","description":"rent","lines":['
        '["00000000-0000-0000-0000-000000000001","DEBIT",100,"INR"],'
        '["00000000-0000-0000-0000-000000000002","CREDIT",100,"INR"]'
        '],"reverses":null}'
    )
    assert request().fingerprint() == hashlib.sha256(encoding.encode()).hexdigest()


@pytest.mark.parametrize("amount", [0, -1])
def test_a_line_needs_a_positive_amount(amount: int) -> None:
    with pytest.raises(ValueError, match="positive"):
        LineSpec(A, Direction.DEBIT, Money(amount, "INR"))
