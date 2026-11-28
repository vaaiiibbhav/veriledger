"""journal entries and lines, with database-enforced ledger rules

Invariants added, all checked by the database for every writer:
- an entry has at least two lines, and debits equal credits for each currency;
- lines can only be added by the transaction that created the entry;
- an account that does not allow negatives never has a negative balance;
- a line uses its account's currency;
- a reversal mirrors an original exactly, once, and never reverses a reversal;
- entries and lines are never updated, deleted or truncated.

The checks run from deferred constraint triggers on both tables. The trigger on the
lines matters: `SET CONSTRAINTS ... IMMEDIATE` can run a pending check early, so every
line must queue its own check.

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-28
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op
from sqlalchemy.dialects import postgresql

revision: str = "0003"
down_revision: str | Sequence[str] | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

BALANCE_VIEW = """
CREATE VIEW v_account_balance AS
SELECT a.id AS account_id,
       a.currency,
       COALESCE(
           SUM(CASE WHEN (a.type IN ('ASSET', 'EXPENSE')) = (l.direction = 'DEBIT')
                    THEN l.amount_minor ELSE -l.amount_minor END),
           0
       )::bigint AS balance_minor
FROM account a
LEFT JOIN journal_line l ON l.account_id = a.id
GROUP BY a.id, a.currency
"""

# VOLATILE (the default) is essential: each statement then takes a new snapshot, so the
# balance read after the lock wait sees the lines the previous lock holder committed.
# ponytail: the check runs once per line, so it is quadratic in the lines of one entry
# and re-sums each account's history. Fine for small entries; materialise balances
# only when a committed benchmark shows the need.
CHECK_ENTRY = """
CREATE FUNCTION ledger_check_entry(p_entry_id uuid) RETURNS void
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_entry journal_entry%ROWTYPE;
    v_account record;
BEGIN
    -- With a fixed snapshot the balance below would miss concurrently committed lines,
    -- and locking without updating raises no serialization error.
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'ledger postings require READ COMMITTED isolation'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'ledger_isolation_level';
    END IF;

    SELECT * INTO v_entry FROM journal_entry WHERE id = p_entry_id;
    IF NOT FOUND OR v_entry.created_xact <> pg_current_xact_id()::text::bigint THEN
        RAISE EXCEPTION 'journal entry % was not created by this transaction', p_entry_id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'ledger_entry_sealed';
    END IF;

    IF (SELECT count(*) FROM journal_line WHERE entry_id = p_entry_id) < 2 THEN
        RAISE EXCEPTION 'journal entry % has fewer than two lines', p_entry_id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'ledger_entry_min_lines';
    END IF;

    IF EXISTS (
        SELECT 1 FROM journal_line WHERE entry_id = p_entry_id
        GROUP BY currency
        HAVING SUM(CASE WHEN direction = 'DEBIT' THEN amount_minor ELSE -amount_minor END) <> 0
    ) THEN
        RAISE EXCEPTION 'journal entry % does not balance', p_entry_id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'ledger_entry_balanced';
    END IF;

    -- Committers that share an account run one at a time, in account-id order.
    -- NO KEY UPDATE: plain FOR UPDATE would conflict with the KEY SHARE locks taken by
    -- the lines' foreign keys, and any two postings to one account would deadlock.
    PERFORM 1 FROM account
     WHERE id IN (SELECT account_id FROM journal_line WHERE entry_id = p_entry_id)
     ORDER BY id
       FOR NO KEY UPDATE;

    -- One account per query, so the filter reaches the view's grouped scan.
    FOR v_account IN
        SELECT a.id FROM account a
         WHERE a.id IN (SELECT account_id FROM journal_line WHERE entry_id = p_entry_id)
           AND NOT a.allow_negative
         ORDER BY a.id
    LOOP
        IF (SELECT balance_minor FROM v_account_balance WHERE account_id = v_account.id) < 0 THEN
            RAISE EXCEPTION 'account % would have a negative balance', v_account.id
                USING ERRCODE = 'check_violation', CONSTRAINT = 'account_balance_sign';
        END IF;
    END LOOP;

    IF v_entry.reverses_entry_id IS NULL THEN
        RETURN;
    END IF;

    IF EXISTS (
        SELECT 1 FROM journal_entry
         WHERE id = v_entry.reverses_entry_id AND reverses_entry_id IS NOT NULL
    ) THEN
        RAISE EXCEPTION 'journal entry % reverses a reversal', p_entry_id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'ledger_reversal_of_reversal';
    END IF;

    IF EXISTS (
        WITH mine AS (
            SELECT account_id, currency, amount_minor, direction
              FROM journal_line WHERE entry_id = p_entry_id
        ), mirror AS (
            SELECT account_id, currency, amount_minor,
                   CASE direction WHEN 'DEBIT' THEN 'CREDIT'::line_direction
                                  ELSE 'DEBIT'::line_direction END AS direction
              FROM journal_line WHERE entry_id = v_entry.reverses_entry_id
        )
        (SELECT * FROM mine EXCEPT ALL SELECT * FROM mirror)
        UNION ALL
        (SELECT * FROM mirror EXCEPT ALL SELECT * FROM mine)
    ) THEN
        RAISE EXCEPTION 'journal entry % does not mirror the entry it reverses', p_entry_id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'ledger_reversal_mirror';
    END IF;
END
$$
"""

# SECURITY DEFINER so that these may call the check, which no other role may execute.
CHECK_NEW_ENTRY = """
CREATE FUNCTION ledger_check_new_entry() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    PERFORM ledger_check_entry(NEW.id);
    RETURN NULL;
END
$$
"""

CHECK_NEW_LINE = """
CREATE FUNCTION ledger_check_new_line() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    PERFORM ledger_check_entry(NEW.entry_id);
    RETURN NULL;
END
$$
"""

REFUSE_MUTATION = """
CREATE FUNCTION ledger_refuse_mutation() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    RAISE EXCEPTION '% is append-only', TG_TABLE_NAME
        USING ERRCODE = 'restrict_violation', CONSTRAINT = 'ledger_immutable';
END
$$
"""

FUNCTIONS = (
    "ledger_check_entry(uuid)",
    "ledger_check_new_entry()",
    "ledger_check_new_line()",
    "ledger_refuse_mutation()",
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
    op.execute("SET LOCAL lock_timeout = '5s'")  # the foreign key locks `account`
    op.create_table(
        "journal_entry",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_xact",
            sa.BigInteger(),
            server_default=sa.text("pg_current_xact_id()::text::bigint"),
            nullable=False,
        ),
        sa.Column(
            "posted_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("actor", sa.Text(), nullable=False),
        sa.Column("reverses_entry_id", sa.Uuid(), nullable=True),
        sa.CheckConstraint("btrim(actor) <> ''", name=op.f("ck_journal_entry_actor_not_blank")),
        sa.CheckConstraint(
            "reverses_entry_id <> id", name=op.f("ck_journal_entry_not_self_reversal")
        ),
        sa.ForeignKeyConstraint(
            ["reverses_entry_id"],
            ["journal_entry.id"],
            name=op.f("fk_journal_entry_reverses_entry_id_journal_entry"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_journal_entry")),
        sa.UniqueConstraint("reverses_entry_id", name=op.f("uq_journal_entry_reverses_entry_id")),
    )
    op.create_table(
        "journal_line",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("entry_id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("currency", sa.CHAR(3), nullable=False),
        sa.Column(
            "direction",
            postgresql.ENUM("DEBIT", "CREDIT", name="line_direction"),
            nullable=False,
        ),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("amount_minor > 0", name=op.f("ck_journal_line_amount_positive")),
        sa.ForeignKeyConstraint(
            ["account_id", "currency"],
            ["account.id", "account.currency"],
            name=op.f("fk_journal_line_account_id_account"),
        ),
        sa.ForeignKeyConstraint(
            ["entry_id"],
            ["journal_entry.id"],
            name=op.f("fk_journal_line_entry_id_journal_entry"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_journal_line")),
    )
    op.create_index(op.f("ix_journal_line_account_id"), "journal_line", ["account_id"])
    op.create_index(op.f("ix_journal_line_entry_id"), "journal_line", ["entry_id"])
    op.execute(BALANCE_VIEW)

    for function in (CHECK_ENTRY, CHECK_NEW_ENTRY, CHECK_NEW_LINE, REFUSE_MUTATION):
        op.execute(function)
    for signature in FUNCTIONS:
        op.execute(f"REVOKE EXECUTE ON FUNCTION {signature} FROM PUBLIC")

    for table, check in (
        ("journal_entry", "ledger_check_new_entry"),
        ("journal_line", "ledger_check_new_line"),
    ):
        op.execute(
            f"CREATE CONSTRAINT TRIGGER {table}_check AFTER INSERT ON {table} "
            f"DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION {check}()"
        )
        op.execute(
            f"CREATE TRIGGER {table}_immutable BEFORE UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION ledger_refuse_mutation()"
        )
        op.execute(
            f"CREATE TRIGGER {table}_no_truncate BEFORE TRUNCATE ON {table} "
            "FOR EACH STATEMENT EXECUTE FUNCTION ledger_refuse_mutation()"
        )

    # Column lists keep server-controlled columns out of the application's reach.
    op.execute("GRANT SELECT ON journal_entry, journal_line, v_account_balance TO veriledger_app")
    op.execute(
        "GRANT INSERT (id, description, actor, reverses_entry_id) ON journal_entry "
        "TO veriledger_app"
    )
    op.execute(
        "GRANT INSERT (entry_id, account_id, currency, direction, amount_minor) "
        "ON journal_line TO veriledger_app"
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    _refuse_data_loss("journal_entry")  # lines cannot exist without an entry
    op.execute("DROP VIEW v_account_balance")
    op.drop_table("journal_line")  # its triggers and grants go with it
    op.drop_table("journal_entry")
    for signature in FUNCTIONS:
        op.execute(f"DROP FUNCTION {signature}")
    op.execute("DROP TYPE line_direction")
