"""idempotency registry

Invariants added: one (client_id, key) pair is claimed at most once; a claim points at a
journal entry that exists when the claiming transaction commits; claims are never
updated, deleted or truncated.

Revision ID: 0004
Revises: 0003
Create Date: 2026-11-28
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

revision: str = "0004"
down_revision: str | Sequence[str] | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _refuse_data_loss(table: str) -> None:
    allowed = context.get_x_argument(as_dictionary=True).get("allow_data_loss") == "true"
    # Lock first, so that no row can be committed between this check and the drop.
    # `table` is a literal from this file, never input.
    op.execute(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE")
    query = f"SELECT EXISTS (SELECT 1 FROM {table})"  # noqa: S608
    if op.get_bind().exec_driver_sql(query).scalar() and not allowed:
        raise RuntimeError(f"{table} has rows; rerun with -x allow_data_loss=true to drop it")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")  # the foreign key locks `journal_entry`
    op.create_table(
        "idempotency_key",
        sa.Column("client_id", sa.Text(), nullable=False),
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("request_fingerprint", sa.Text(), nullable=False),
        sa.Column("entry_id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "btrim(client_id) <> '' AND char_length(client_id) <= 255",
            name=op.f("ck_idempotency_key_client_id_valid"),
        ),
        sa.CheckConstraint(
            "btrim(key) <> '' AND char_length(key) <= 255",
            name=op.f("ck_idempotency_key_key_valid"),
        ),
        sa.CheckConstraint(
            "request_fingerprint ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_idempotency_key_fingerprint_format"),
        ),
        sa.ForeignKeyConstraint(
            ["entry_id"],
            ["journal_entry.id"],
            name=op.f("fk_idempotency_key_entry_id_journal_entry"),
            deferrable=True,
            initially="DEFERRED",
        ),
        sa.PrimaryKeyConstraint("client_id", "key", name=op.f("pk_idempotency_key")),
    )
    op.execute(
        "CREATE TRIGGER idempotency_key_immutable BEFORE UPDATE OR DELETE ON idempotency_key "
        "FOR EACH ROW EXECUTE FUNCTION ledger_refuse_mutation()"
    )
    op.execute(
        "CREATE TRIGGER idempotency_key_no_truncate BEFORE TRUNCATE ON idempotency_key "
        "FOR EACH STATEMENT EXECUTE FUNCTION ledger_refuse_mutation()"
    )
    op.execute("GRANT SELECT, INSERT ON idempotency_key TO veriledger_app")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    _refuse_data_loss("idempotency_key")
    op.drop_table("idempotency_key")  # its triggers and grants go with it
