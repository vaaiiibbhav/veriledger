"""The outbox table. Database triggers add its rows; the relay and the consumers update
only the delivery columns (ADR-0004)."""

import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Identity,
    Index,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy import text as sql
from sqlalchemy.orm import Mapped, mapped_column

from veriledger.db import Base


class Topic(enum.StrEnum):
    TXN_ACCEPTED = "txn.accepted"
    RISK_EVALUATE = "risk.evaluate"
    SETTLEMENT_RECEIVED = "settlement.received"


_OPEN = "processed_at IS NULL AND dead_lettered_at IS NULL"


class OutboxEvent(Base):
    __tablename__ = "outbox_events"
    __table_args__ = (
        UniqueConstraint("topic", "aggregate_id"),
        CheckConstraint(
            "topic IN ('txn.accepted', 'risk.evaluate', 'settlement.received')",
            name="topic_known",
        ),
        CheckConstraint("processed_at IS NULL OR dead_lettered_at IS NULL", name="closed_once"),
        Index(None, "id", postgresql_where=sql(f"published_at IS NULL AND {_OPEN}")),
        Index(None, "published_at", postgresql_where=sql(_OPEN)),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    topic: Mapped[str] = mapped_column(Text)
    aggregate_id: Mapped[uuid.UUID]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    publish_count: Mapped[int] = mapped_column(server_default="0")
    attempts: Mapped[int] = mapped_column(server_default="0")
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    dead_lettered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
