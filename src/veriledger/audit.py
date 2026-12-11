"""The audit log (I8). Database triggers write it; this module only names the actor."""

from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, Connection, DateTime, Identity, Index, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from veriledger.db import Base


def set_actor(conn: Connection, actor: str) -> None:
    """Name who is acting, for the audit log. Lasts until the transaction ends. The
    database records this claim but cannot verify it (ADR-0005)."""
    conn.execute(text("SELECT set_config('veriledger.actor', :actor, true)"), {"actor": actor})


class AuditLog(Base):
    """Append-only. The app role may only read it."""

    __tablename__ = "audit_log"
    __table_args__ = (Index(None, "table_name", "row_id"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    db_role: Mapped[str] = mapped_column(Text)
    actor: Mapped[str | None] = mapped_column(Text)
    action: Mapped[str] = mapped_column(Text)
    table_name: Mapped[str] = mapped_column(Text)
    row_id: Mapped[str] = mapped_column(Text)
    before: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    after: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
