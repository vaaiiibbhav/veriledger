"""chart of accounts

Invariants: account codes are unique and not blank; currencies are three uppercase
letters. The app role can create and read accounts but cannot change or delete them,
so an account's type, currency and overdraft rule are fixed once it exists.

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-28
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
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
    op.create_table(
        "account",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("code", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column(
            "type",
            sa.Enum("ASSET", "LIABILITY", "EQUITY", "INCOME", "EXPENSE", name="account_type"),
            nullable=False,
        ),
        sa.Column("currency", sa.CHAR(3), nullable=False),
        sa.Column("allow_negative", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint("btrim(code) <> ''", name=op.f("ck_account_code_not_blank")),
        sa.CheckConstraint("currency ~ '^[A-Z]{3}$'", name=op.f("ck_account_currency_format")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_account")),
        sa.UniqueConstraint("code", name=op.f("uq_account_code")),
        sa.UniqueConstraint("id", "currency", name=op.f("uq_account_id")),
    )
    op.execute("GRANT SELECT, INSERT ON account TO veriledger_app")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    _refuse_data_loss("account")
    op.drop_table("account")  # grants go with the table
    op.execute("DROP TYPE account_type")
