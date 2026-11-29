import hashlib
from dataclasses import replace
from uuid import UUID

import pytest

from veriledger.intake.models import PaymentKind
from veriledger.intake.service import PaymentRequest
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


def test_naming_a_payment_changes_the_fingerprint() -> None:
    """Absent, the payment id is not encoded at all, so older fingerprints still match
    (see the stability test above)."""
    assert request().fingerprint() != request(transaction_id=UUID(int=7)).fingerprint()


PAYMENT = PaymentRequest(
    external_ref="invoice-1",
    kind=PaymentKind.PAYOUT,
    debit_account_id=A,
    credit_account_id=B,
    money=Money(100, "INR"),
    counterparty_ref="vendor-9",
    description="rent",
)


@pytest.mark.parametrize(
    "changes",
    [
        {"external_ref": "invoice-2"},
        {"kind": PaymentKind.TRANSFER},
        {"debit_account_id": UUID(int=3)},
        {"credit_account_id": UUID(int=3)},
        {"money": Money(101, "INR")},
        {"money": Money(100, "USD")},
        {"counterparty_ref": "vendor-8"},
        {"counterparty_ref": None},
        {"description": "rent!"},
    ],
)
def test_the_payment_fingerprint_changes_with_the_request(changes: dict[str, object]) -> None:
    assert PAYMENT.fingerprint() != replace(PAYMENT, **changes).fingerprint()  # type: ignore[arg-type]


def test_the_payment_fingerprint_is_stable_across_releases() -> None:
    encoding = (
        '{"amount_minor":100,"counterparty_ref":"vendor-9",'
        '"credit_account_id":"00000000-0000-0000-0000-000000000002","currency":"INR",'
        '"debit_account_id":"00000000-0000-0000-0000-000000000001",'
        '"description":"rent","external_ref":"invoice-1","kind":"PAYOUT"}'
    )
    assert PAYMENT.fingerprint() == hashlib.sha256(encoding.encode()).hexdigest()


@pytest.mark.parametrize("amount", [0, -1])
def test_a_payment_needs_a_positive_amount(amount: int) -> None:
    with pytest.raises(ValueError, match="positive"):
        replace(PAYMENT, money=Money(amount, "INR"))


@pytest.mark.parametrize("amount", [0, -1])
def test_a_line_needs_a_positive_amount(amount: int) -> None:
    with pytest.raises(ValueError, match="positive"):
        LineSpec(A, Direction.DEBIT, Money(amount, "INR"))
