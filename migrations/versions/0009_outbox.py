"""the outbox: one event for every new payment and journal entry

Invariants added, for every writer, including SQL that bypasses the services:
- a new payment queues `txn.accepted`, and a new journal entry queues `risk.evaluate`,
  in the same transaction, so a rolled-back row queues nothing;
- there is at most one event per topic and row, and it is closed only one way:
  processed, or dead-lettered;
- the app role may update only the delivery columns. It cannot add, remove or rewrite
  an event.

Rows that exist before this revision get no event.

Revision ID: 0009
Revises: 0008
Create Date: 2026-11-29
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

revision: str = "0009"
down_revision: str | Sequence[str] | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# SECURITY DEFINER: the app role cannot insert events itself.
OUTBOX_EMIT = """
CREATE FUNCTION outbox_emit() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    INSERT INTO outbox_events (topic, aggregate_id) VALUES (TG_ARGV[0], NEW.id);
    RETURN NULL;
END
$$
"""

# Table -> the topic its new rows are announced on.
EMITTERS = {"payment_transaction": "txn.accepted", "journal_entry": "risk.evaluate"}

DELIVERY_COLUMNS = (
    "published_at, publish_count, attempts, processed_at, dead_lettered_at, last_error"
)


def _refuse_data_loss(table: str) -> None:
    allowed = context.get_x_argument(as_dictionary=True).get("allow_data_loss") == "true"
    # Lock first, so that no row can be committed between this check and the drop.
    # `table` is a literal from this file, never input.
    op.execute(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE")
    query = f"SELECT EXISTS (SELECT 1 FROM {table})"  # noqa: S608
    if op.get_bind().exec_driver_sql(query).scalar() and not allowed:
        raise RuntimeError(f"{table} has rows; rerun with -x allow_data_loss=true to drop it")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")  # the triggers lock two existing tables
    op.create_table(
        "outbox_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("topic", sa.Text(), nullable=False),
        sa.Column("aggregate_id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("publish_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("dead_lettered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "topic IN ('txn.accepted', 'risk.evaluate')",
            name=op.f("ck_outbox_events_topic_known"),
        ),
        sa.CheckConstraint(
            "processed_at IS NULL OR dead_lettered_at IS NULL",
            name=op.f("ck_outbox_events_closed_once"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_outbox_events")),
        sa.UniqueConstraint("topic", "aggregate_id", name=op.f("uq_outbox_events_topic")),
    )
    # The relay's two scans: waiting to be published, and published but still open.
    op.create_index(
        op.f("ix_outbox_events_id"),
        "outbox_events",
        ["id"],
        postgresql_where=sa.text(
            "published_at IS NULL AND processed_at IS NULL AND dead_lettered_at IS NULL"
        ),
    )
    op.create_index(
        op.f("ix_outbox_events_published_at"),
        "outbox_events",
        ["published_at"],
        postgresql_where=sa.text("processed_at IS NULL AND dead_lettered_at IS NULL"),
    )
    op.execute(OUTBOX_EMIT)
    op.execute("REVOKE EXECUTE ON FUNCTION outbox_emit() FROM PUBLIC")
    for table, topic in EMITTERS.items():
        op.execute(
            f"CREATE TRIGGER {table}_outbox AFTER INSERT ON {table} "
            f"FOR EACH ROW EXECUTE FUNCTION outbox_emit('{topic}')"
        )
    op.execute("GRANT SELECT ON outbox_events TO veriledger_app")
    op.execute(f"GRANT UPDATE ({DELIVERY_COLUMNS}) ON outbox_events TO veriledger_app")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    _refuse_data_loss("outbox_events")
    for table in EMITTERS:
        op.execute(f"DROP TRIGGER {table}_outbox ON {table}")
    op.drop_table("outbox_events")  # its grants go with it
    op.execute("DROP FUNCTION outbox_emit()")
