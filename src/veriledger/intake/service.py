"""Accepting a payment: stored now as ACCEPTED, posted to the ledger later.

Intake never checks balances. The answer could be stale by posting time, so the posting
itself decides.
"""

from dataclasses import dataclass
from uuid import UUID, uuid4

from sqlalchemy import Engine, insert

from veriledger.audit import set_actor
from veriledger.intake.models import PaymentKind, PaymentTransaction
from veriledger.ledger import errors
from veriledger.ledger.money import Money
from veriledger.ledger.service import (
    claim_key,
    domain_errors,
    fingerprint_of,
    require_identifiers,
    stored_claim,
)


@dataclass(frozen=True)
class PaymentRequest:
    external_ref: str
    kind: PaymentKind
    debit_account_id: UUID
    credit_account_id: UUID
    money: Money
    counterparty_ref: str | None
    description: str

    def __post_init__(self) -> None:
        if self.money.amount_minor <= 0:
            raise ValueError("a payment amount must be positive")

    def fingerprint(self) -> str:
        # The actor is left out: a retry after a key rotation is still the same request.
        return fingerprint_of(
            {
                "external_ref": self.external_ref,
                "kind": self.kind,
                "debit_account_id": str(self.debit_account_id),
                "credit_account_id": str(self.credit_account_id),
                "amount_minor": self.money.amount_minor,
                "currency": self.money.currency,
                "counterparty_ref": self.counterparty_ref,
                "description": self.description,
            }
        )


@dataclass(frozen=True)
class SubmitResult:
    payment_id: UUID
    replayed: bool


def submit_payment(
    engine: Engine, *, client_id: str, idempotency_key: str, actor: str, request: PaymentRequest
) -> SubmitResult:
    """Claim the key and store the payment in one transaction. A refused request leaves
    its key free."""
    require_identifiers(client_id=client_id, idempotency_key=idempotency_key, actor=actor)
    fingerprint = request.fingerprint()
    payment_id = uuid4()
    with domain_errors(), engine.begin() as conn:
        if not claim_key(conn, client_id, idempotency_key, fingerprint, payment_id=payment_id):
            stored = stored_claim(conn, client_id, idempotency_key, fingerprint)
            if stored.payment_id is None:  # a ledger claim: its fingerprint cannot match
                raise errors.IdempotencyConflictError
            return SubmitResult(stored.payment_id, replayed=True)
        set_actor(conn, actor)
        conn.execute(
            insert(PaymentTransaction).values(
                id=payment_id,
                client_id=client_id,
                external_ref=request.external_ref,
                kind=request.kind,
                debit_account_id=request.debit_account_id,
                credit_account_id=request.credit_account_id,
                currency=request.money.currency,
                amount_minor=request.money.amount_minor,
                counterparty_ref=request.counterparty_ref,
                description=request.description,
                actor=actor,
            )
        )
    return SubmitResult(payment_id, replayed=False)
