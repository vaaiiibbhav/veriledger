"""audit log, API keys and app-role timeouts

Invariants added:
- every insert, update and delete on accounts, journal entries and API keys writes an
  audit row naming the database login, the claimed actor and the row before and after;
- the audit log is append-only, and only the database's own triggers write it;
- the app role can read API keys but never write them.

Also sets the app role's session timeouts in this database (ADR-0005).

Revision ID: 0007
Revises: 0006
Create Date: 2026-11-29
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op
from sqlalchemy.dialects import postgresql

revision: str = "0007"
down_revision: str | Sequence[str] | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# The key hash stays out of the log. `session_user` is the login: unlike `current_user`,
# SECURITY DEFINER does not change it. The actor is whatever the transaction claims.
AUDIT_ROW_CHANGE = """
CREATE FUNCTION audit_row_change() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_before jsonb;
    v_after jsonb;
BEGIN
    IF TG_OP <> 'INSERT' THEN
        v_before := to_jsonb(OLD) - 'secret_hash';
    END IF;
    IF TG_OP <> 'DELETE' THEN
        v_after := to_jsonb(NEW) - 'secret_hash';
    END IF;
    INSERT INTO audit_log (db_role, actor, action, table_name, row_id, before, after)
    VALUES (session_user, NULLIF(current_setting('veriledger.actor', true), ''), TG_OP,
            TG_TABLE_NAME, COALESCE(v_after, v_before) ->> TG_ARGV[0], v_before, v_after);
    RETURN NULL;
END
$$
"""

# Table -> the column that identifies a row.
AUDITED = {"account": "id", "journal_entry": "id", "api_key": "id"}

# Starting values, not tuned.
APP_TIMEOUTS = {
    "lock_timeout": "5s",
    "statement_timeout": "10s",
    "idle_in_transaction_session_timeout": "15s",
}


def _refuse_data_loss(table: str) -> None:
    allowed = context.get_x_argument(as_dictionary=True).get("allow_data_loss") == "true"
    # Lock first, so that no row can be committed between this check and the drop.
    # `table` is a literal from this file, never input.
    op.execute(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE")
    query = f"SELECT EXISTS (SELECT 1 FROM {table})"  # noqa: S608
    if op.get_bind().exec_driver_sql(query).scalar() and not allowed:
        raise RuntimeError(f"{table} has rows; rerun with -x allow_data_loss=true to drop it")


def _alter_app_role(action: str) -> None:
    """A role setting scoped to this database, so that migrating one database never
    changes another. `action` is built from literals in this file."""
    bind = op.get_bind()
    name = bind.exec_driver_sql("SELECT current_database()").scalar_one()
    database = bind.dialect.identifier_preparer.quote(name)
    op.execute(f"ALTER ROLE veriledger_app IN DATABASE {database} {action}")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")  # the triggers lock the M1 tables
    op.create_table(
        "audit_log",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column(
            "occurred_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("db_role", sa.Text(), nullable=False),
        sa.Column("actor", sa.Text(), nullable=True),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("table_name", sa.Text(), nullable=False),
        sa.Column("row_id", sa.Text(), nullable=False),
        sa.Column("before", postgresql.JSONB(), nullable=True),
        sa.Column("after", postgresql.JSONB(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_audit_log")),
    )
    op.create_index(op.f("ix_audit_log_table_name"), "audit_log", ["table_name", "row_id"])
    op.create_table(
        "api_key",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("client_id", sa.Text(), nullable=False),
        sa.Column("secret_hash", sa.Text(), nullable=False),
        sa.Column("scopes", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("id ~ '^[0-9a-f]{16}$'", name=op.f("ck_api_key_id_format")),
        sa.CheckConstraint(
            "btrim(client_id) <> '' AND char_length(client_id) <= 255 "
            "AND NOT starts_with(client_id, 'system:')",
            name=op.f("ck_api_key_client_id_valid"),
        ),
        sa.CheckConstraint(
            "secret_hash ~ '^[0-9a-f]{64}$'", name=op.f("ck_api_key_secret_hash_format")
        ),
        sa.CheckConstraint(
            "cardinality(scopes) > 0 AND scopes <@ ARRAY['read', 'transactions:write']::text[]",
            name=op.f("ck_api_key_scopes_valid"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_api_key")),
    )

    op.execute(AUDIT_ROW_CHANGE)
    op.execute("REVOKE EXECUTE ON FUNCTION audit_row_change() FROM PUBLIC")
    for table, key in AUDITED.items():
        op.execute(
            f"CREATE TRIGGER {table}_audit AFTER INSERT OR UPDATE OR DELETE ON {table} "
            f"FOR EACH ROW EXECUTE FUNCTION audit_row_change('{key}')"
        )
    op.execute(
        "CREATE TRIGGER audit_log_immutable BEFORE UPDATE OR DELETE ON audit_log "
        "FOR EACH ROW EXECUTE FUNCTION ledger_refuse_mutation()"
    )
    op.execute(
        "CREATE TRIGGER audit_log_no_truncate BEFORE TRUNCATE ON audit_log "
        "FOR EACH STATEMENT EXECUTE FUNCTION ledger_refuse_mutation()"
    )
    op.execute("GRANT SELECT ON audit_log, api_key TO veriledger_app")

    for setting, value in APP_TIMEOUTS.items():
        _alter_app_role(f"SET {setting} = '{value}'")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    _refuse_data_loss("api_key")  # first: adding a key also writes to the audit log
    _refuse_data_loss("audit_log")
    for setting in APP_TIMEOUTS:
        _alter_app_role(f"RESET {setting}")
    for table in AUDITED:
        op.execute(f"DROP TRIGGER {table}_audit ON {table}")
    op.drop_table("api_key")  # its grants go with it
    op.drop_table("audit_log")  # and its triggers
    op.execute("DROP FUNCTION audit_row_change()")
