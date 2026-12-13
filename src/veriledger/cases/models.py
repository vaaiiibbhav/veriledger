"""Cases, decisions and approvals (ADR-0009). Mirrors revision 0013, so that autogenerate
sees no difference (`alembic check`). The rules on them live in the database."""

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
    func,
)
from sqlalchemy import text as sql
from sqlalchemy.orm import Mapped, mapped_column

from veriledger.db import Base


class Outcome(enum.StrEnum):
    FALSE_POSITIVE = "FALSE_POSITIVE"
    CONFIRMED = "CONFIRMED"
    ACKNOWLEDGED = "ACKNOWLEDGED"
    MATCH_PAYMENT = "MATCH_PAYMENT"
    WRITE_OFF = "WRITE_OFF"
    REVERSE_PAYMENT = "REVERSE_PAYMENT"


MOVES_MONEY = frozenset({Outcome.MATCH_PAYMENT, Outcome.WRITE_OFF, Outcome.REVERSE_PAYMENT})


class Verdict(enum.StrEnum):
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


LABELS = "outcome IN ('FALSE_POSITIVE', 'CONFIRMED', 'ACKNOWLEDGED')"


class ReviewCase(Base):
    """One per risk flag and per reconciliation exception, opened by a trigger."""

    __tablename__ = "review_case"
    __table_args__ = (
        CheckConstraint("(anomaly_id IS NULL) <> (exception_id IS NULL)", name="one_subject"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    anomaly_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("reconciliation_anomalies.id"), unique=True
    )
    exception_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("reconciliation_exception.id"), unique=True
    )
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class CaseDecision(Base):
    """A label, final at once, or a proposal that moves money once it is approved."""

    __tablename__ = "case_decision"
    __table_args__ = (
        UniqueConstraint("id", "case_id"),  # target of the approval's composite key
        UniqueConstraint("decided_by", "idempotency_key"),
        Index(None, "case_id", unique=True, postgresql_where=sql(LABELS)),
        CheckConstraint(
            "(payment_id IS NOT NULL) = (outcome = 'MATCH_PAYMENT')", name="payment_named"
        ),
        CheckConstraint("char_length(reason) BETWEEN 1 AND 1000", name="reason_length"),
        CheckConstraint(
            "char_length(decided_by) BETWEEN 1 AND 255 "
            "AND char_length(idempotency_key) BETWEEN 1 AND 255",
            name="names_length",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    case_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("review_case.id"))
    outcome: Mapped[Outcome] = mapped_column(Enum(Outcome, name="case_outcome"))
    payment_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("payment_transaction.id"))
    reason: Mapped[str] = mapped_column(Text)
    decided_by: Mapped[str] = mapped_column(Text)
    idempotency_key: Mapped[str] = mapped_column(Text)
    fingerprint: Mapped[str] = mapped_column(CHAR(64))
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class CaseApproval(Base):
    """A second person's verdict on a proposal. Money moves only when it approves."""

    __tablename__ = "case_approval"
    __table_args__ = (
        ForeignKeyConstraint(
            ["decision_id", "case_id"], ["case_decision.id", "case_decision.case_id"]
        ),
        UniqueConstraint("approved_by", "idempotency_key"),
        Index(None, "case_id", unique=True, postgresql_where=sql("verdict = 'APPROVED'")),
        CheckConstraint("verdict = 'APPROVED' OR entry_id IS NULL", name="entry_if_approved"),
        CheckConstraint("char_length(reason) BETWEEN 1 AND 1000", name="reason_length"),
        CheckConstraint(
            "char_length(approved_by) BETWEEN 1 AND 255 "
            "AND char_length(idempotency_key) BETWEEN 1 AND 255",
            name="names_length",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    decision_id: Mapped[int] = mapped_column(BigInteger, unique=True)
    case_id: Mapped[int] = mapped_column(BigInteger)
    verdict: Mapped[Verdict] = mapped_column(Enum(Verdict, name="approval_verdict"))
    reason: Mapped[str] = mapped_column(Text)
    approved_by: Mapped[str] = mapped_column(Text)
    idempotency_key: Mapped[str] = mapped_column(Text)
    fingerprint: Mapped[str] = mapped_column(CHAR(64))
    entry_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("journal_entry.id"), unique=True)
    approved_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
