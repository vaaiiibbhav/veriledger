"""Settlement and reconciliation tables (ADR-0008). The migrations own the DDL; keep these
in step (`alembic check`)."""

import enum
import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    CHAR,
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy import text as sql
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from veriledger.db import Base
from veriledger.ledger.money import MAX_AMOUNT_MINOR

MAX_LINES = 100_000


class SettlementDirection(enum.StrEnum):
    IN = "IN"  # the bank received money: the external account is debited
    OUT = "OUT"  # the bank paid money out: the external account is credited


class MatchMethod(enum.StrEnum):
    EXACT = "EXACT"
    FEE = "FEE"
    UNREFERENCED = "UNREFERENCED"
    MANUAL = "MANUAL"  # a person's approved decision (ADR-0009)


class ExceptionKind(enum.StrEnum):
    MISSING_INTERNALLY = "MISSING_INTERNALLY"
    AMBIGUOUS_MATCH = "AMBIGUOUS_MATCH"
    AMOUNT_MISMATCH = "AMOUNT_MISMATCH"
    DUPLICATE_SETTLEMENT = "DUPLICATE_SETTLEMENT"
    LATE_SETTLEMENT = "LATE_SETTLEMENT"
    MISSING_IN_SETTLEMENT = "MISSING_IN_SETTLEMENT"


# What each kind names: a line, a payment, or both.
_KIND_NAMES = (
    "(kind IN ('MISSING_INTERNALLY', 'AMBIGUOUS_MATCH') "
    "AND settlement_line_id IS NOT NULL AND payment_id IS NULL) OR "
    "(kind IN ('AMOUNT_MISMATCH', 'DUPLICATE_SETTLEMENT', 'LATE_SETTLEMENT') "
    "AND settlement_line_id IS NOT NULL AND payment_id IS NOT NULL) OR "
    "(kind = 'MISSING_IN_SETTLEMENT' AND settlement_line_id IS NULL AND payment_id IS NOT NULL)"
)
# Kinds of which a payment has at most one.
ONCE_PER_PAYMENT = "kind IN ('AMOUNT_MISMATCH', 'LATE_SETTLEMENT', 'MISSING_IN_SETTLEMENT')"


def _text_valid(column: str) -> str:
    return f"btrim({column}) <> '' AND char_length({column}) <= 255"


class SettlementTerms(Base):
    """How one external account settles. The app role only reads it."""

    __tablename__ = "settlement_terms"
    __table_args__ = (
        ForeignKeyConstraint(["account_id", "currency"], ["account.id", "account.currency"]),
        ForeignKeyConstraint(["fee_account_id", "currency"], ["account.id", "account.currency"]),
        ForeignKeyConstraint(
            ["difference_account_id", "currency"], ["account.id", "account.currency"]
        ),
        # Target of the batch's composite key: a batch uses its account's currency.
        UniqueConstraint("account_id", "currency"),
        CheckConstraint(
            f"fee_tolerance_minor >= 0 AND fee_tolerance_minor <= {MAX_AMOUNT_MINOR}",
            name="fee_tolerance_valid",
        ),
        CheckConstraint("settle_within_days BETWEEN 1 AND 365", name="window_valid"),
        CheckConstraint("fee_account_id <> account_id", name="fee_account_differs"),
        CheckConstraint("difference_account_id <> account_id", name="difference_account_differs"),
    )

    account_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    currency: Mapped[str] = mapped_column(CHAR(3))
    fee_account_id: Mapped[uuid.UUID]
    fee_tolerance_minor: Mapped[int] = mapped_column(BigInteger)
    settle_within_days: Mapped[int]
    # Where an approved decision posts a difference (ADR-0009). Unset: none can be approved.
    difference_account_id: Mapped[uuid.UUID | None]


class SettlementBatch(Base):
    """One settlement file. Append-only; sealed by the transaction that imported it."""

    __tablename__ = "settlement_batch"
    __table_args__ = (
        ForeignKeyConstraint(
            ["account_id", "currency"],
            ["settlement_terms.account_id", "settlement_terms.currency"],
        ),
        UniqueConstraint("account_id", "batch_ref"),
        CheckConstraint(_text_valid("batch_ref"), name="batch_ref_valid"),
        CheckConstraint("file_sha256 ~ '^[0-9a-f]{64}$'", name="sha256_format"),
        CheckConstraint(f"line_count BETWEEN 0 AND {MAX_LINES}", name="line_count_valid"),
        CheckConstraint("btrim(actor) <> ''", name="actor_not_blank"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    account_id: Mapped[uuid.UUID]
    currency: Mapped[str] = mapped_column(CHAR(3))
    batch_ref: Mapped[str] = mapped_column(Text)
    value_date: Mapped[date] = mapped_column(Date)
    file_sha256: Mapped[str] = mapped_column(Text)
    line_count: Mapped[int]
    # IN minus OUT, in minor units.
    net_minor: Mapped[int] = mapped_column(BigInteger)
    actor: Mapped[str] = mapped_column(Text)
    created_xact: Mapped[int] = mapped_column(
        BigInteger, server_default=sql("pg_current_xact_id()::text::bigint")
    )
    imported_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class SettlementLine(Base):
    """One line of a settlement file, as the bank sent it. Append-only."""

    __tablename__ = "settlement_line"
    __table_args__ = (
        UniqueConstraint("line_number", "batch_id"),
        UniqueConstraint("bank_ref", "batch_id"),
        # Target of the exception's composite key: an exception's line is in its batch.
        UniqueConstraint("id", "batch_id"),
        CheckConstraint("line_number > 0", name="line_number_positive"),
        CheckConstraint(_text_valid("bank_ref"), name="bank_ref_valid"),
        CheckConstraint(_text_valid("our_reference"), name="our_reference_valid"),
        CheckConstraint("amount_minor > 0", name="amount_positive"),
        CheckConstraint(f"amount_minor <= {MAX_AMOUNT_MINOR}", name="amount_within_limit"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    batch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("settlement_batch.id"), index=True)
    line_number: Mapped[int]
    bank_ref: Mapped[str] = mapped_column(Text)
    # Whatever the bank echoed back; normally a payment id.
    our_reference: Mapped[str | None] = mapped_column(Text)
    direction: Mapped[SettlementDirection] = mapped_column(
        Enum(SettlementDirection, name="settlement_direction")
    )
    amount_minor: Mapped[int] = mapped_column(BigInteger)


class SettlementMatch(Base):
    """A line settling a payment. Append-only; one per line and one per payment (I6)."""

    __tablename__ = "settlement_match"
    __table_args__ = (
        CheckConstraint("fee_minor >= 0", name="fee_not_negative"),
        CheckConstraint("(fee_minor = 0) = (fee_entry_id IS NULL)", name="fee_has_entry"),
        CheckConstraint("(method = 'FEE') = (fee_minor > 0)", name="fee_method"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    settlement_line_id: Mapped[int] = mapped_column(ForeignKey("settlement_line.id"), unique=True)
    payment_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("payment_transaction.id"), unique=True)
    method: Mapped[MatchMethod] = mapped_column(Enum(MatchMethod, name="settlement_match_method"))
    fee_minor: Mapped[int] = mapped_column(BigInteger, server_default="0")
    fee_entry_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("journal_entry.id"), unique=True
    )
    matched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ReconciliationException(Base):
    """Something that did not add up. Append-only; resolved in M4, with cases."""

    __tablename__ = "reconciliation_exception"
    __table_args__ = (
        ForeignKeyConstraint(
            ["settlement_line_id", "batch_id"],
            ["settlement_line.id", "settlement_line.batch_id"],
        ),
        UniqueConstraint("settlement_line_id", "kind"),
        Index(None, "payment_id", "kind", unique=True, postgresql_where=sql(ONCE_PER_PAYMENT)),
        CheckConstraint(_KIND_NAMES, name="kind_names"),
        CheckConstraint("jsonb_typeof(evidence) = 'object'", name="evidence_is_object"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    kind: Mapped[ExceptionKind] = mapped_column(
        Enum(ExceptionKind, name="reconciliation_exception_kind")
    )
    batch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("settlement_batch.id"), index=True)
    settlement_line_id: Mapped[int | None] = mapped_column(BigInteger)
    payment_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("payment_transaction.id"))
    evidence: Mapped[dict[str, Any]] = mapped_column(JSONB)
    raised_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ReconciliationRun(Base):
    """A batch's reconciliation, finished. At most one per batch."""

    __tablename__ = "reconciliation_run"

    batch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("settlement_batch.id"), primary_key=True)
    completed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
