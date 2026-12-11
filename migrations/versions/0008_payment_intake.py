"""payment intake: payments, their agreement with the ledger, and one entry each

Invariants added, all checked by the database for every writer:
- a payment is AWAITING_SETTLEMENT exactly when it has an original journal entry, and
  that entry moves exactly the payment's money, in two lines (checked at commit);
- a payment leaves ACCEPTED once, and nothing else about it ever changes;
- a payment has at most one original journal entry (amendment C2);
- payments are never deleted or truncated;
- an idempotency claim names exactly one result: a journal entry or a payment.

The agreement check runs from deferred triggers on the payments and on the journal
lines. A trigger on `journal_entry` would add nothing: every entry needs at least two
lines, so the line trigger always queues the check. The line trigger is also what
closes the `SET CONSTRAINTS ... IMMEDIATE` bypass (see revision 0003).

Revision ID: 0008
Revises: 0007
Create Date: 2026-11-29
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op
from sqlalchemy.dialects import postgresql

revision: str = "0008"
down_revision: str | Sequence[str] | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CHECK_AGREEMENT = """
CREATE FUNCTION payment_check_agreement(p_payment_id uuid) RETURNS void
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_payment payment_transaction%ROWTYPE;
    v_entry_id uuid;
    v_found boolean := false;
BEGIN
    SELECT * INTO v_payment FROM payment_transaction WHERE id = p_payment_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'payment % does not exist', p_payment_id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'payment_entry_agreement';
    END IF;

    -- Reversals may name the payment too; only original entries settle it.
    FOR v_entry_id IN
        SELECT id FROM journal_entry
         WHERE transaction_id = p_payment_id AND reverses_entry_id IS NULL
    LOOP
        v_found := true;
        IF EXISTS (
            WITH actual AS (
                SELECT account_id, currency, amount_minor, direction
                  FROM journal_line WHERE entry_id = v_entry_id
            ), wanted (account_id, currency, amount_minor, direction) AS (
                VALUES (v_payment.debit_account_id, v_payment.currency,
                        v_payment.amount_minor, 'DEBIT'::line_direction),
                       (v_payment.credit_account_id, v_payment.currency,
                        v_payment.amount_minor, 'CREDIT'::line_direction)
            )
            (SELECT * FROM actual EXCEPT ALL SELECT * FROM wanted)
            UNION ALL
            (SELECT * FROM wanted EXCEPT ALL SELECT * FROM actual)
        ) THEN
            RAISE EXCEPTION 'journal entry % does not match payment %', v_entry_id, p_payment_id
                USING ERRCODE = 'check_violation', CONSTRAINT = 'payment_entry_agreement';
        END IF;
    END LOOP;

    IF v_found <> (v_payment.state = 'AWAITING_SETTLEMENT') THEN
        RAISE EXCEPTION 'payment % is % but its journal entry says otherwise',
                p_payment_id, v_payment.state
            USING ERRCODE = 'check_violation', CONSTRAINT = 'payment_entry_agreement';
    END IF;
END
$$
"""

CHECK_PAYMENT_ROW = """
CREATE FUNCTION payment_check_row() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    PERFORM payment_check_agreement(NEW.id);
    RETURN NULL;
END
$$
"""

# An entry that is missing is refused by the ledger's own check on the same line.
CHECK_PAYMENT_LINE = """
CREATE FUNCTION payment_check_new_line() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_payment_id uuid;
BEGIN
    SELECT transaction_id INTO v_payment_id FROM journal_entry WHERE id = NEW.entry_id;
    IF v_payment_id IS NOT NULL THEN
        PERFORM payment_check_agreement(v_payment_id);
    END IF;
    RETURN NULL;
END
$$
"""

GUARD_TRANSITION = """
CREATE FUNCTION payment_guard_transition() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    IF OLD.state = 'ACCEPTED' AND NEW.state <> 'ACCEPTED'
       AND to_jsonb(NEW) - 'state' - 'error_code' = to_jsonb(OLD) - 'state' - 'error_code' THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'payment % cannot change this way from state %', OLD.id, OLD.state
        USING ERRCODE = 'check_violation', CONSTRAINT = 'payment_transition';
END
$$
"""

FUNCTIONS = (
    "payment_check_agreement(uuid)",
    "payment_check_row()",
    "payment_check_new_line()",
    "payment_guard_transition()",
)

INSERT_COLUMNS = (
    "id, client_id, external_ref, kind, debit_account_id, credit_account_id, currency, "
    "amount_minor, counterparty_ref, description, actor"
)


def _refuse_data_loss(table: str) -> None:
    allowed = context.get_x_argument(as_dictionary=True).get("allow_data_loss") == "true"
    # Lock first, so that no row can be committed between this check and the drop.
    # `table` is a literal from this file, never input.
    op.execute(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE")
    query = f"SELECT EXISTS (SELECT 1 FROM {table})"  # noqa: S608
    if op.get_bind().exec_driver_sql(query).scalar() and not allowed:
        raise RuntimeError(f"{table} has rows; rerun with -x allow_data_loss=true to drop it")


def _check_name(name: str) -> str:
    return op.f(f"ck_payment_transaction_{name}")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")  # alters the journal and the registry
    op.create_table(
        "payment_transaction",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("client_id", sa.Text(), nullable=False),
        sa.Column("external_ref", sa.Text(), nullable=False),
        sa.Column(
            "kind",
            sa.Enum("PAYMENT", "PAYOUT", "TRANSFER", name="payment_kind"),
            nullable=False,
        ),
        sa.Column("debit_account_id", sa.Uuid(), nullable=False),
        sa.Column("credit_account_id", sa.Uuid(), nullable=False),
        sa.Column("currency", sa.CHAR(3), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("counterparty_ref", sa.Text(), nullable=True),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("actor", sa.Text(), nullable=False),
        sa.Column(
            "state",
            sa.Enum("ACCEPTED", "AWAITING_SETTLEMENT", "REJECTED", "FAILED", name="payment_state"),
            server_default="ACCEPTED",
            nullable=False,
        ),
        sa.Column("error_code", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint("amount_minor > 0", name=_check_name("amount_positive")),
        sa.CheckConstraint(
            "debit_account_id <> credit_account_id", name=_check_name("distinct_accounts")
        ),
        sa.CheckConstraint(
            "kind <> 'PAYOUT' OR counterparty_ref IS NOT NULL",
            name=_check_name("payout_counterparty"),
        ),
        sa.CheckConstraint(
            "btrim(client_id) <> '' AND char_length(client_id) <= 255",
            name=_check_name("client_id_valid"),
        ),
        sa.CheckConstraint(
            "btrim(external_ref) <> '' AND char_length(external_ref) <= 255",
            name=_check_name("external_ref_valid"),
        ),
        sa.CheckConstraint(
            "btrim(counterparty_ref) <> '' AND char_length(counterparty_ref) <= 255",
            name=_check_name("counterparty_ref_valid"),
        ),
        sa.CheckConstraint(
            "char_length(description) <= 1000", name=_check_name("description_valid")
        ),
        sa.CheckConstraint("btrim(actor) <> ''", name=_check_name("actor_not_blank")),
        sa.CheckConstraint(
            "(state IN ('REJECTED', 'FAILED')) = (error_code IS NOT NULL)",
            name=_check_name("error_matches_state"),
        ),
        sa.ForeignKeyConstraint(
            ["debit_account_id", "currency"],
            ["account.id", "account.currency"],
            name=op.f("fk_payment_transaction_debit_account_id_account"),
        ),
        sa.ForeignKeyConstraint(
            ["credit_account_id", "currency"],
            ["account.id", "account.currency"],
            name=op.f("fk_payment_transaction_credit_account_id_account"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_payment_transaction")),
        sa.UniqueConstraint(
            "client_id", "external_ref", name=op.f("uq_payment_transaction_client_id")
        ),
    )

    op.add_column("journal_entry", sa.Column("transaction_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        op.f("fk_journal_entry_transaction_id_payment_transaction"),
        "journal_entry",
        "payment_transaction",
        ["transaction_id"],
        ["id"],
    )
    op.create_index(
        op.f("ix_journal_entry_transaction_id"),
        "journal_entry",
        ["transaction_id"],
        unique=True,
        postgresql_where=sa.text("reverses_entry_id IS NULL"),
    )

    # The registry now also records payment submissions.
    op.add_column("idempotency_key", sa.Column("payment_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        op.f("fk_idempotency_key_payment_id_payment_transaction"),
        "idempotency_key",
        "payment_transaction",
        ["payment_id"],
        ["id"],
        deferrable=True,
        initially="DEFERRED",  # the key is claimed before its payment is inserted
    )
    op.alter_column("idempotency_key", "entry_id", existing_type=postgresql.UUID(), nullable=True)
    op.create_check_constraint(
        op.f("ck_idempotency_key_one_result"),
        "idempotency_key",
        "num_nonnulls(entry_id, payment_id) = 1",
    )

    for function in (CHECK_AGREEMENT, CHECK_PAYMENT_ROW, CHECK_PAYMENT_LINE, GUARD_TRANSITION):
        op.execute(function)
    for signature in FUNCTIONS:
        op.execute(f"REVOKE EXECUTE ON FUNCTION {signature} FROM PUBLIC")
    for table, events, function in (
        ("payment_transaction", "INSERT OR UPDATE", "payment_check_row"),
        ("journal_line", "INSERT", "payment_check_new_line"),
    ):
        op.execute(
            f"CREATE CONSTRAINT TRIGGER {table}_agreement AFTER {events} ON {table} "
            f"DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION {function}()"
        )
    op.execute(
        "CREATE TRIGGER payment_transaction_transition BEFORE UPDATE ON payment_transaction "
        "FOR EACH ROW EXECUTE FUNCTION payment_guard_transition()"
    )
    op.execute(
        "CREATE TRIGGER payment_transaction_immutable BEFORE DELETE ON payment_transaction "
        "FOR EACH ROW EXECUTE FUNCTION ledger_refuse_mutation()"
    )
    op.execute(
        "CREATE TRIGGER payment_transaction_no_truncate BEFORE TRUNCATE ON payment_transaction "
        "FOR EACH STATEMENT EXECUTE FUNCTION ledger_refuse_mutation()"
    )
    op.execute(
        "CREATE TRIGGER payment_transaction_audit AFTER INSERT OR UPDATE OR DELETE "
        "ON payment_transaction FOR EACH ROW EXECUTE FUNCTION audit_row_change('id')"
    )

    op.execute("GRANT SELECT ON payment_transaction TO veriledger_app")
    op.execute(f"GRANT INSERT ({INSERT_COLUMNS}) ON payment_transaction TO veriledger_app")
    op.execute("GRANT UPDATE (state, error_code) ON payment_transaction TO veriledger_app")
    op.execute("GRANT INSERT (transaction_id) ON journal_entry TO veriledger_app")
    op.execute("GRANT INSERT (payment_id) ON idempotency_key TO veriledger_app")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    _refuse_data_loss("payment_transaction")
    # Payment claims have no place in the old registry. With no payments there are none;
    # otherwise the caller allowed data loss. Journal entries stay, losing the link.
    op.execute("ALTER TABLE idempotency_key DISABLE TRIGGER idempotency_key_immutable")
    op.execute("DELETE FROM idempotency_key WHERE payment_id IS NOT NULL")
    op.execute("ALTER TABLE idempotency_key ENABLE TRIGGER idempotency_key_immutable")
    op.drop_constraint(op.f("ck_idempotency_key_one_result"), "idempotency_key", type_="check")
    op.drop_column("idempotency_key", "payment_id")  # its foreign key and grant go with it
    op.alter_column("idempotency_key", "entry_id", existing_type=postgresql.UUID(), nullable=False)
    op.execute("DROP TRIGGER journal_line_agreement ON journal_line")
    op.drop_column("journal_entry", "transaction_id")  # with its index, key and grant
    op.drop_table("payment_transaction")  # its triggers and grants go with it
    for signature in FUNCTIONS:
        op.execute(f"DROP FUNCTION {signature}")
    op.execute("DROP TYPE payment_state")
    op.execute("DROP TYPE payment_kind")
