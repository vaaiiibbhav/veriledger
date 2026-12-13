"""The payment table. The migrations own the DDL; keep this in step (`alembic check`)."""

import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    CHAR,
    BigInteger,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKeyConstraint,
    Index,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy import text as sql
from sqlalchemy.orm import Mapped, mapped_column

from veriledger.db import Base
from veriledger.ledger.money import MAX_AMOUNT_MINOR


class PaymentKind(enum.StrEnum):
    PAYMENT = "PAYMENT"
    PAYOUT = "PAYOUT"
    TRANSFER = "TRANSFER"


class PaymentState(enum.StrEnum):
    ACCEPTED = "ACCEPTED"
    AWAITING_SETTLEMENT = "AWAITING_SETTLEMENT"
    SETTLED = "SETTLED"
    MISMATCHED = "MISMATCHED"
    RETURNED = "RETURNED"  # the bank never moved it, and a person reversed it (ADR-0009)
    REJECTED = "REJECTED"
    FAILED = "FAILED"


# Payments a settlement run looks for: those to match, and those it must wait for.
_OPEN = "state IN ('ACCEPTED', 'AWAITING_SETTLEMENT')"


class PaymentTransaction(Base):
    """A requested movement of money. Only `state` and `error_code` ever change."""

    __tablename__ = "payment_transaction"
    __table_args__ = (
        # The composite keys make both accounts use the payment's currency.
        ForeignKeyConstraint(["debit_account_id", "currency"], ["account.id", "account.currency"]),
        ForeignKeyConstraint(["credit_account_id", "currency"], ["account.id", "account.currency"]),
        UniqueConstraint("client_id", "external_ref"),
        CheckConstraint("amount_minor > 0", name="amount_positive"),
        CheckConstraint(f"amount_minor <= {MAX_AMOUNT_MINOR}", name="amount_within_limit"),
        CheckConstraint("debit_account_id <> credit_account_id", name="distinct_accounts"),
        CheckConstraint(
            "kind <> 'PAYOUT' OR counterparty_ref IS NOT NULL", name="payout_counterparty"
        ),
        CheckConstraint(
            "btrim(client_id) <> '' AND char_length(client_id) <= 255", name="client_id_valid"
        ),
        CheckConstraint(
            "btrim(external_ref) <> '' AND char_length(external_ref) <= 255",
            name="external_ref_valid",
        ),
        CheckConstraint(
            "btrim(counterparty_ref) <> '' AND char_length(counterparty_ref) <= 255",
            name="counterparty_ref_valid",
        ),
        CheckConstraint("char_length(description) <= 1000", name="description_valid"),
        CheckConstraint("btrim(actor) <> ''", name="actor_not_blank"),
        CheckConstraint(
            "(state IN ('REJECTED', 'FAILED')) = (error_code IS NOT NULL)",
            name="error_matches_state",
        ),
        # Reconciliation's candidates: what an external account still waits for.
        Index(None, "debit_account_id", postgresql_where=sql(_OPEN)),
        Index(None, "credit_account_id", postgresql_where=sql(_OPEN)),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    client_id: Mapped[str] = mapped_column(Text)
    external_ref: Mapped[str] = mapped_column(Text)
    kind: Mapped[PaymentKind] = mapped_column(Enum(PaymentKind, name="payment_kind"))
    debit_account_id: Mapped[uuid.UUID]
    credit_account_id: Mapped[uuid.UUID]
    currency: Mapped[str] = mapped_column(CHAR(3))
    amount_minor: Mapped[int] = mapped_column(BigInteger)
    counterparty_ref: Mapped[str | None] = mapped_column(Text)
    description: Mapped[str] = mapped_column(Text)
    actor: Mapped[str] = mapped_column(Text)
    state: Mapped[PaymentState] = mapped_column(
        Enum(PaymentState, name="payment_state"), server_default="ACCEPTED"
    )
    error_code: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
