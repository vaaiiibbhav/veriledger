"""ORM models. The migrations own the DDL; these must stay in step with them (`alembic check`)."""

import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    CHAR,
    BigInteger,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Text,
    UniqueConstraint,
    false,
    func,
)
from sqlalchemy import text as sql
from sqlalchemy.orm import Mapped, mapped_column

from veriledger.db import Base
from veriledger.ledger.money import MAX_AMOUNT_MINOR


class AccountType(enum.StrEnum):
    ASSET = "ASSET"
    LIABILITY = "LIABILITY"
    EQUITY = "EQUITY"
    INCOME = "INCOME"
    EXPENSE = "EXPENSE"


class Direction(enum.StrEnum):
    DEBIT = "DEBIT"
    CREDIT = "CREDIT"


class Account(Base):
    __tablename__ = "account"
    __table_args__ = (
        CheckConstraint("btrim(code) <> ''", name="code_not_blank"),
        CheckConstraint("currency ~ '^[A-Z]{3}$'", name="currency_format"),
        # A balance held at a bank or payment provider (ADR-0008).
        CheckConstraint("NOT settles_externally OR type = 'ASSET'", name="external_is_asset"),
        # Target of the journal line's composite foreign key.
        UniqueConstraint("id", "currency"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, server_default=sql("gen_random_uuid()"))
    code: Mapped[str] = mapped_column(Text, unique=True)
    name: Mapped[str] = mapped_column(Text)
    type: Mapped[AccountType] = mapped_column(Enum(AccountType, name="account_type"))
    currency: Mapped[str] = mapped_column(CHAR(3))
    allow_negative: Mapped[bool] = mapped_column(server_default=false())
    # Payments touching it wait for the bank's settlement file (ADR-0008).
    settles_externally: Mapped[bool] = mapped_column(server_default=false())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class JournalEntry(Base):
    """Append-only. `created_xact` and `posted_at` are set by the server only."""

    __tablename__ = "journal_entry"
    __table_args__ = (
        CheckConstraint("btrim(actor) <> ''", name="actor_not_blank"),
        CheckConstraint("reverses_entry_id <> id", name="not_self_reversal"),
        # At most one original entry for each payment (C2). Reversals may name it too.
        Index(
            None, "transaction_id", unique=True, postgresql_where=sql("reverses_entry_id IS NULL")
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    # The creating transaction: lines may only be added by that transaction.
    created_xact: Mapped[int] = mapped_column(
        BigInteger, server_default=sql("pg_current_xact_id()::text::bigint")
    )
    posted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    description: Mapped[str] = mapped_column(Text)
    actor: Mapped[str] = mapped_column(Text)
    reverses_entry_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("journal_entry.id"), unique=True
    )
    # The business transaction the entry settles. The table lives in `intake.models`.
    transaction_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("payment_transaction.id"))


class JournalLine(Base):
    """Append-only. The composite key makes a line use its account's currency."""

    __tablename__ = "journal_line"
    __table_args__ = (
        ForeignKeyConstraint(["account_id", "currency"], ["account.id", "account.currency"]),
        CheckConstraint("amount_minor > 0", name="amount_positive"),
        CheckConstraint(f"amount_minor <= {MAX_AMOUNT_MINOR}", name="amount_within_limit"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    entry_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("journal_entry.id"), index=True)
    account_id: Mapped[uuid.UUID] = mapped_column(index=True)
    currency: Mapped[str] = mapped_column(CHAR(3))
    direction: Mapped[Direction] = mapped_column(Enum(Direction, name="line_direction"))
    amount_minor: Mapped[int] = mapped_column(BigInteger)


class IdempotencyKey(Base):
    """One row per accepted request, written in the same transaction as its result: a
    journal entry, or a payment to be posted later."""

    __tablename__ = "idempotency_key"
    __table_args__ = (
        CheckConstraint(
            "btrim(client_id) <> '' AND char_length(client_id) <= 255", name="client_id_valid"
        ),
        CheckConstraint("btrim(key) <> '' AND char_length(key) <= 255", name="key_valid"),
        CheckConstraint("request_fingerprint ~ '^[0-9a-f]{64}$'", name="fingerprint_format"),
        CheckConstraint("num_nonnulls(entry_id, payment_id) = 1", name="one_result"),
    )

    client_id: Mapped[str] = mapped_column(Text, primary_key=True)
    key: Mapped[str] = mapped_column(Text, primary_key=True)
    request_fingerprint: Mapped[str] = mapped_column(Text)
    # Deferred: the key is claimed before its result is inserted.
    entry_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("journal_entry.id", deferrable=True, initially="DEFERRED")
    )
    payment_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("payment_transaction.id", deferrable=True, initially="DEFERRED")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
