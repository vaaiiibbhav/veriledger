"""limits on amounts, and a reversal belongs to its original's payment

Invariants added:
- a journal line or a payment carries at most 10**12 minor units, so one account needs
  more than nine million of them before its balance can leave BIGINT's range;
- a reversal names the same payment as the entry it reverses, or none if that has none.

Existing rows must already meet the limits: adding the checks validates them, and the
upgrade fails rather than skip any. Existing reversals are not checked again: the entry
check runs only when an entry is posted.

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-12
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0011"
down_revision: str | Sequence[str] | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LIMIT = "amount_minor <= 1000000000000"

# Revision 0005's function with one more rule, after the mirror check.
CHECK_ENTRY = """
CREATE OR REPLACE FUNCTION ledger_check_entry(p_entry_id uuid) RETURNS void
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

    -- An entry is open only in the transaction that created it. That transaction is
    -- recognised by its id and its start time: ids start again after a logical restore.
    SELECT * INTO v_entry FROM journal_entry WHERE id = p_entry_id;
    IF NOT FOUND
       OR v_entry.created_xact <> pg_current_xact_id()::text::bigint
       OR v_entry.posted_at <> transaction_timestamp() THEN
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

    -- The original must already be sealed. Lines added to it later would re-check only
    -- the original, and this reversal would silently stop mirroring it.
    IF EXISTS (
        SELECT 1 FROM journal_entry
         WHERE id = v_entry.reverses_entry_id
           AND created_xact = pg_current_xact_id()::text::bigint
           AND posted_at = transaction_timestamp()
    ) THEN
        RAISE EXCEPTION 'journal entry % reverses an entry of its own transaction', p_entry_id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'ledger_reversal_same_transaction';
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

    -- A reversal moves the original's money back, so it belongs to the same payment, or
    -- to none. Naming another would hide the movement from that payment's history.
    IF (SELECT transaction_id FROM journal_entry WHERE id = v_entry.reverses_entry_id)
           IS DISTINCT FROM v_entry.transaction_id THEN
        RAISE EXCEPTION 'journal entry % names another payment than the entry it reverses',
                p_entry_id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'ledger_reversal_payment';
    END IF;
END
$$
"""

# Revision 0005's function, verbatim, restored on downgrade.
PREVIOUS_CHECK_ENTRY = """
CREATE OR REPLACE FUNCTION ledger_check_entry(p_entry_id uuid) RETURNS void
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

    -- An entry is open only in the transaction that created it. That transaction is
    -- recognised by its id and its start time: ids start again after a logical restore.
    SELECT * INTO v_entry FROM journal_entry WHERE id = p_entry_id;
    IF NOT FOUND
       OR v_entry.created_xact <> pg_current_xact_id()::text::bigint
       OR v_entry.posted_at <> transaction_timestamp() THEN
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

    -- The original must already be sealed. Lines added to it later would re-check only
    -- the original, and this reversal would silently stop mirroring it.
    IF EXISTS (
        SELECT 1 FROM journal_entry
         WHERE id = v_entry.reverses_entry_id
           AND created_xact = pg_current_xact_id()::text::bigint
           AND posted_at = transaction_timestamp()
    ) THEN
        RAISE EXCEPTION 'journal entry % reverses an entry of its own transaction', p_entry_id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'ledger_reversal_same_transaction';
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


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    for table in ("journal_line", "payment_transaction"):
        op.create_check_constraint(op.f(f"ck_{table}_amount_within_limit"), table, LIMIT)
    # CREATE OR REPLACE keeps the function's owner and its revoked EXECUTE privilege.
    op.execute(CHECK_ENTRY)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(PREVIOUS_CHECK_ENTRY)
    for table in ("payment_transaction", "journal_line"):
        op.drop_constraint(op.f(f"ck_{table}_amount_within_limit"), table, type_="check")
