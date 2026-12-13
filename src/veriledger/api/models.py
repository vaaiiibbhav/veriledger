"""API keys. Only the admin role writes them (ADR-0005)."""

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Text, func
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from veriledger.db import Base


class ApiKey(Base):
    __tablename__ = "api_key"
    __table_args__ = (
        CheckConstraint("id ~ '^[0-9a-f]{16}$'", name="id_format"),
        # `system:` client ids belong to workers.
        CheckConstraint(
            "btrim(client_id) <> '' AND char_length(client_id) <= 255 "
            "AND NOT starts_with(client_id, 'system:')",
            name="client_id_valid",
        ),
        CheckConstraint("secret_hash ~ '^[0-9a-f]{64}$'", name="secret_hash_format"),
        CheckConstraint(
            "cardinality(scopes) > 0 AND scopes <@ "
            "ARRAY['read', 'transactions:write', 'cases:read', 'cases:write']::text[]",
            name="scopes_valid",
        ),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    client_id: Mapped[str] = mapped_column(Text)
    secret_hash: Mapped[str] = mapped_column(Text)
    scopes: Mapped[list[str]] = mapped_column(ARRAY(Text))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
