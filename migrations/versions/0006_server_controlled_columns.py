"""the server sets ids and timestamps on every ledger table

Revision 0003 granted INSERT by column on the journal, so the application cannot pick
an entry's transaction id or backdate it. This applies the same rule to the accounts
and the idempotency registry: their ids and `created_at` come from column defaults.

Revision ID: 0006
Revises: 0005
Create Date: 2026-11-28
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0006"
down_revision: str | Sequence[str] | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ACCOUNT_COLUMNS = "code, name, type, currency, allow_negative"
CLAIM_COLUMNS = "client_id, key, request_fingerprint, entry_id"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("REVOKE INSERT ON account, idempotency_key FROM veriledger_app")
    op.execute(f"GRANT INSERT ({ACCOUNT_COLUMNS}) ON account TO veriledger_app")
    op.execute(f"GRANT INSERT ({CLAIM_COLUMNS}) ON idempotency_key TO veriledger_app")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    # A table-wide REVOKE leaves column grants in place, so revoke them by name.
    op.execute(f"REVOKE INSERT ({ACCOUNT_COLUMNS}) ON account FROM veriledger_app")
    op.execute(f"REVOKE INSERT ({CLAIM_COLUMNS}) ON idempotency_key FROM veriledger_app")
    op.execute("GRANT INSERT ON account, idempotency_key TO veriledger_app")
