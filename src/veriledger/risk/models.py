"""The flag and threshold tables. The migrations own the DDL; keep these in step
(`alembic check`). This module must not import scikit-learn: the API loads it."""

import enum
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Double,
    ForeignKey,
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


class RuleCode(enum.StrEnum):
    DUPLICATE_PAYOUT = "DUPLICATE_PAYOUT"
    VELOCITY_SPIKE = "VELOCITY_SPIKE"


class FlagSource(enum.StrEnum):
    RULE = "RULE"
    MODEL = "MODEL"


_KNOWN_RULES = "rule_code IN ('DUPLICATE_PAYOUT', 'VELOCITY_SPIKE')"
# A score is not evidence, so a rule's flag and the model's never share a row.
_ONE_KIND = (
    "(source = 'RULE' AND rule_code IS NOT NULL AND rule_version IS NOT NULL "
    "AND anomaly_score IS NULL) OR (source = 'MODEL' AND rule_code IS NULL "
    "AND rule_version IS NULL AND anomaly_score IS NOT NULL)"
)


class Anomaly(Base):
    """A flag on a journal entry. Append-only, and advice only."""

    __tablename__ = "reconciliation_anomalies"
    __table_args__ = (
        CheckConstraint(_ONE_KIND, name="one_kind"),
        CheckConstraint(_KNOWN_RULES, name="rule_code_known"),
        CheckConstraint("rule_version > 0", name="rule_version_positive"),
        CheckConstraint("anomaly_score > 0 AND anomaly_score <= 1", name="score_in_range"),
        CheckConstraint("related_entry_id <> entry_id", name="related_differs"),
        CheckConstraint("jsonb_typeof(evidence) = 'object'", name="evidence_is_object"),
        # Model rows have no rule code, and NULLs are distinct, so this binds rules only.
        UniqueConstraint("rule_code", "entry_id"),
        Index(None, "entry_id", unique=True, postgresql_where=sql("source = 'MODEL'")),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    source: Mapped[str] = mapped_column(Text)
    rule_code: Mapped[str | None] = mapped_column(Text)
    rule_version: Mapped[int | None]
    anomaly_score: Mapped[float | None] = mapped_column(Double)
    entry_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("journal_entry.id"))
    related_entry_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("journal_entry.id"))
    evidence: Mapped[dict[str, Any]] = mapped_column(JSONB)
    detected_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class RiskRuleConfig(Base):
    """A rule's thresholds. The app role only reads them."""

    __tablename__ = "risk_rule_config"
    __table_args__ = (
        CheckConstraint(_KNOWN_RULES, name="rule_code_known"),
        CheckConstraint("jsonb_typeof(params) = 'object'", name="params_is_object"),
    )

    rule_code: Mapped[str] = mapped_column(Text, primary_key=True)
    params: Mapped[dict[str, Any]] = mapped_column(JSONB)
