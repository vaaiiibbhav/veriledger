"""settlement files, matches, exceptions, and two new payment states

Invariants added, all checked by the database for every writer (ADR-0008):
- only an ASSET account can settle externally, and that is fixed when it is opened;
- a payment moves ACCEPTED -> AWAITING_SETTLEMENT | SETTLED | REJECTED | FAILED and
  AWAITING_SETTLEMENT -> SETTLED | MISMATCHED, and nothing else about it changes;
- a payment has its original entry exactly when it is AWAITING_SETTLEMENT, SETTLED or
  MISMATCHED. It is SETTLED exactly when it has a match, or touches no external account;
  MISMATCHED exactly when it has an AMOUNT_MISMATCH exception and no match (at commit);
- a batch of one account is never dated before one already imported;
- a batch is sealed: only the transaction that imported it adds its lines, and at commit
  their count and net total are what the batch says;
- a line is matched at most once and a payment settled at most once (I6);
- a match agrees with its payment: account, currency and direction, amounts that differ
  by exactly the fee, a fee within tolerance, and a fee entry that moves exactly the fee
  from the fee account to the external account (at commit);
- a line has at most one outcome that ends it (a match, or one of four exceptions), and
  a finished run leaves every line of its batch with one;
- batches, lines, matches, exceptions and runs are append-only, and all of them and the
  settlement terms are audited. The app role only reads the terms.

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-13
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op
from sqlalchemy.dialects import postgresql

revision: str = "0012"
down_revision: str | Sequence[str] | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

MAX_AMOUNT = 1000000000000
OLD_STATES = "'ACCEPTED', 'AWAITING_SETTLEMENT', 'REJECTED', 'FAILED'"
NEW_STATES = "'ACCEPTED', 'AWAITING_SETTLEMENT', 'SETTLED', 'MISMATCHED', 'REJECTED', 'FAILED'"
ERROR_MATCHES_STATE = "(state IN ('REJECTED', 'FAILED')) = (error_code IS NOT NULL)"
TOPICS_BEFORE = "topic IN ('txn.accepted', 'risk.evaluate')"
TOPICS_AFTER = "topic IN ('txn.accepted', 'risk.evaluate', 'settlement.received')"
# Payments a settlement run looks for: those to match, and those it must wait for.
OPEN = "state IN ('ACCEPTED', 'AWAITING_SETTLEMENT')"
EXCEPTION_KINDS = (
    "MISSING_INTERNALLY",
    "AMBIGUOUS_MATCH",
    "AMOUNT_MISMATCH",
    "DUPLICATE_SETTLEMENT",
    "LATE_SETTLEMENT",
    "MISSING_IN_SETTLEMENT",
)
KIND_NAMES = (
    "(kind IN ('MISSING_INTERNALLY', 'AMBIGUOUS_MATCH') "
    "AND settlement_line_id IS NOT NULL AND payment_id IS NULL) OR "
    "(kind IN ('AMOUNT_MISMATCH', 'DUPLICATE_SETTLEMENT', 'LATE_SETTLEMENT') "
    "AND settlement_line_id IS NOT NULL AND payment_id IS NOT NULL) OR "
    "(kind = 'MISSING_IN_SETTLEMENT' AND settlement_line_id IS NULL AND payment_id IS NOT NULL)"
)
ONCE_PER_PAYMENT = "kind IN ('AMOUNT_MISMATCH', 'LATE_SETTLEMENT', 'MISSING_IN_SETTLEMENT')"

# Revision 0008's function, widened: a posted payment may also be SETTLED or MISMATCHED,
# and its settlement must agree with that.
CHECK_AGREEMENT = """
CREATE OR REPLACE FUNCTION payment_check_agreement(p_payment_id uuid) RETURNS void
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_payment payment_transaction%ROWTYPE;
    v_entry_id uuid;
    v_found boolean := false;
    v_external boolean;
    v_matched boolean;
    v_mismatched boolean;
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

    IF v_found <> (v_payment.state IN ('AWAITING_SETTLEMENT', 'SETTLED', 'MISMATCHED')) THEN
        RAISE EXCEPTION 'payment % is % but its journal entry says otherwise',
                p_payment_id, v_payment.state
            USING ERRCODE = 'check_violation', CONSTRAINT = 'payment_entry_agreement';
    END IF;

    v_external := EXISTS (
        SELECT 1 FROM account
         WHERE id IN (v_payment.debit_account_id, v_payment.credit_account_id)
           AND settles_externally
    );
    v_matched := EXISTS (SELECT 1 FROM settlement_match WHERE payment_id = p_payment_id);
    v_mismatched := EXISTS (
        SELECT 1 FROM reconciliation_exception
         WHERE payment_id = p_payment_id AND kind = 'AMOUNT_MISMATCH'
    );
    IF NOT (CASE v_payment.state
        WHEN 'AWAITING_SETTLEMENT' THEN v_external AND NOT v_matched AND NOT v_mismatched
        WHEN 'SETTLED' THEN v_matched = v_external AND NOT v_mismatched
        WHEN 'MISMATCHED' THEN v_external AND v_mismatched AND NOT v_matched
        ELSE NOT v_matched AND NOT v_mismatched
    END) THEN
        RAISE EXCEPTION 'payment % is % but its settlement says otherwise',
                p_payment_id, v_payment.state
            USING ERRCODE = 'check_violation', CONSTRAINT = 'payment_settlement_agreement';
    END IF;
END
$$
"""

# Revision 0008's function, verbatim.
PREVIOUS_CHECK_AGREEMENT = """
CREATE OR REPLACE FUNCTION payment_check_agreement(p_payment_id uuid) RETURNS void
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

GUARD_TRANSITION = """
CREATE OR REPLACE FUNCTION payment_guard_transition() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    IF to_jsonb(NEW) - 'state' - 'error_code' = to_jsonb(OLD) - 'state' - 'error_code'
       AND ((OLD.state = 'ACCEPTED'
             AND NEW.state IN ('AWAITING_SETTLEMENT', 'SETTLED', 'REJECTED', 'FAILED'))
            OR (OLD.state = 'AWAITING_SETTLEMENT' AND NEW.state IN ('SETTLED', 'MISMATCHED')))
    THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'payment % cannot change this way from state %', OLD.id, OLD.state
        USING ERRCODE = 'check_violation', CONSTRAINT = 'payment_transition';
END
$$
"""

# Revision 0008's function, verbatim.
PREVIOUS_GUARD_TRANSITION = """
CREATE OR REPLACE FUNCTION payment_guard_transition() RETURNS trigger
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

# The terms name an external account and an internal EXPENSE account. EXISTS, not a
# lookup into a variable: a missing row must raise, and NULL never does.
CHECK_TERMS = """
CREATE FUNCTION settlement_check_terms() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM account WHERE id = NEW.account_id AND settles_externally)
       OR NOT EXISTS (
           SELECT 1 FROM account
            WHERE id = NEW.fee_account_id AND type = 'EXPENSE' AND NOT settles_externally
       ) THEN
        RAISE EXCEPTION 'settlement terms need an external account and an EXPENSE fee account'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'settlement_terms_accounts';
    END IF;
    RETURN NEW;
END
$$
"""

# The one lock that orders the work of one bank account. SECURITY DEFINER: the app role
# may take this lock, and has no UPDATE on the terms. FOR NO KEY UPDATE, so that it does
# not wait for the KEY SHARE locks of the batches' foreign keys.
LOCK_ACCOUNT = """
CREATE FUNCTION settlement_lock_account(p_account_id uuid) RETURNS boolean
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    -- A fixed snapshot would read past what the lock holder committed.
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'settlement work requires READ COMMITTED isolation'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'settlement_isolation_level';
    END IF;
    PERFORM 1 FROM settlement_terms WHERE account_id = p_account_id FOR NO KEY UPDATE;
    RETURN FOUND;
END
$$
"""

# Locks in one statement and reads in the next, so the read sees what an earlier
# holder of the lock committed.
BATCH_IN_ORDER = """
CREATE FUNCTION settlement_batch_in_order() RETURNS trigger
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    PERFORM settlement_lock_account(NEW.account_id);
    IF EXISTS (
        SELECT 1 FROM settlement_batch
         WHERE account_id = NEW.account_id AND value_date > NEW.value_date
    ) THEN
        RAISE EXCEPTION 'a batch dated % comes after a later one for this account',
                NEW.value_date
            USING ERRCODE = 'check_violation', CONSTRAINT = 'settlement_batch_order';
    END IF;
    RETURN NEW;
END
$$
"""

# A line joins only a batch created by this transaction, and numbers no further than its
# count. With unique line numbers, no line can follow a passing totals check.
CHECK_NEW_LINE = """
CREATE FUNCTION settlement_check_new_line() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM settlement_batch
         WHERE id = NEW.batch_id
           AND created_xact = pg_current_xact_id()::text::bigint
           AND imported_at = transaction_timestamp()
           AND NEW.line_number <= line_count
    ) THEN
        RAISE EXCEPTION 'a line can only join a batch of this transaction, within its count'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'settlement_batch_sealed';
    END IF;
    RETURN NEW;
END
$$
"""

CHECK_BATCH = """
CREATE FUNCTION settlement_check_batch() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_count bigint;
    v_net numeric;
BEGIN
    SELECT count(*), coalesce(sum(CASE direction WHEN 'IN' THEN amount_minor
                                                 ELSE -amount_minor END), 0)
      INTO v_count, v_net
      FROM settlement_line WHERE batch_id = NEW.id;
    IF v_count <> NEW.line_count OR v_net <> NEW.net_minor THEN
        RAISE EXCEPTION 'batch % has % lines netting %, not % netting %',
                NEW.id, v_count, v_net, NEW.line_count, NEW.net_minor
            USING ERRCODE = 'check_violation', CONSTRAINT = 'settlement_batch_totals';
    END IF;
    RETURN NULL;
END
$$
"""

CHECK_MATCH = """
CREATE FUNCTION settlement_check_match(p_match_id bigint) RETURNS void
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v record;
    v_payment payment_transaction%ROWTYPE;
BEGIN
    SELECT m.*, l.direction, l.amount_minor AS line_minor, l.our_reference,
           b.account_id, b.currency, t.fee_account_id, t.fee_tolerance_minor
      INTO v
      FROM settlement_match m
      JOIN settlement_line l ON l.id = m.settlement_line_id
      JOIN settlement_batch b ON b.id = l.batch_id
      JOIN settlement_terms t ON t.account_id = b.account_id
     WHERE m.id = p_match_id;
    SELECT * INTO v_payment FROM payment_transaction WHERE id = v.payment_id;

    IF v_payment.currency <> v.currency
       OR NOT ((v.direction = 'IN' AND v_payment.debit_account_id = v.account_id)
               OR (v.direction = 'OUT' AND v_payment.credit_account_id = v.account_id))
       OR v.line_minor <> (CASE v.direction WHEN 'IN' THEN v_payment.amount_minor - v.fee_minor
                                           ELSE v_payment.amount_minor + v.fee_minor END)
       OR v.fee_minor > v.fee_tolerance_minor
       OR (v.method IN ('EXACT', 'FEE') AND v.our_reference IS DISTINCT FROM v_payment.id::text)
    THEN
        RAISE EXCEPTION 'settlement match % does not agree with payment %',
                p_match_id, v.payment_id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'settlement_match_agreement';
    END IF;

    IF v.fee_entry_id IS NOT NULL AND (
        EXISTS (
            SELECT 1 FROM journal_entry
             WHERE id = v.fee_entry_id
               AND (transaction_id IS NOT NULL OR reverses_entry_id IS NOT NULL)
        ) OR EXISTS (
            WITH actual AS (
                SELECT account_id, currency, amount_minor, direction
                  FROM journal_line WHERE entry_id = v.fee_entry_id
            ), wanted (account_id, currency, amount_minor, direction) AS (
                VALUES (v.fee_account_id, v.currency, v.fee_minor, 'DEBIT'::line_direction),
                       (v.account_id, v.currency, v.fee_minor, 'CREDIT'::line_direction)
            )
            (SELECT * FROM actual EXCEPT ALL SELECT * FROM wanted)
            UNION ALL
            (SELECT * FROM wanted EXCEPT ALL SELECT * FROM actual)
        )
    ) THEN
        RAISE EXCEPTION 'the fee entry of settlement match % does not move its fee',
                p_match_id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'settlement_match_agreement';
    END IF;
END
$$
"""

CHECK_MATCH_ROW = """
CREATE FUNCTION settlement_check_match_row() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    PERFORM settlement_check_match(NEW.id);
    RETURN NULL;
END
$$
"""

# A fee entry's lines are added before its match exists, and could be added after the
# match was checked early: so new lines check the match again.
CHECK_FEE_LINE = """
CREATE FUNCTION settlement_check_fee_line() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_match_id bigint;
BEGIN
    SELECT id INTO v_match_id FROM settlement_match WHERE fee_entry_id = NEW.entry_id;
    IF FOUND THEN
        PERFORM settlement_check_match(v_match_id);
    END IF;
    RETURN NULL;
END
$$
"""

# A line ends at most once: one match, or one exception of a kind that ends a line, and a
# late settlement only beside a match.
CHECK_OUTCOME = """
CREATE FUNCTION settlement_check_outcome() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_matches bigint;
    v_endings bigint;
BEGIN
    IF NEW.settlement_line_id IS NOT NULL THEN
        SELECT count(*) INTO v_matches
          FROM settlement_match WHERE settlement_line_id = NEW.settlement_line_id;
        SELECT count(*) INTO v_endings
          FROM reconciliation_exception
         WHERE settlement_line_id = NEW.settlement_line_id
           AND kind IN ('MISSING_INTERNALLY', 'AMBIGUOUS_MATCH', 'AMOUNT_MISMATCH',
                        'DUPLICATE_SETTLEMENT');
        IF v_matches + v_endings > 1
           OR (v_matches = 0 AND EXISTS (
                   SELECT 1 FROM reconciliation_exception
                    WHERE settlement_line_id = NEW.settlement_line_id
                      AND kind = 'LATE_SETTLEMENT')) THEN
            RAISE EXCEPTION 'settlement line % has more than one outcome',
                    NEW.settlement_line_id
                USING ERRCODE = 'check_violation', CONSTRAINT = 'settlement_line_outcome';
        END IF;
    END IF;
    IF NEW.payment_id IS NOT NULL THEN
        PERFORM payment_check_agreement(NEW.payment_id);
    END IF;
    RETURN NULL;
END
$$
"""

CHECK_RUN = """
CREATE FUNCTION settlement_check_run() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM settlement_line l
         WHERE l.batch_id = NEW.batch_id
           AND NOT EXISTS (SELECT 1 FROM settlement_match m WHERE m.settlement_line_id = l.id)
           AND NOT EXISTS (
               SELECT 1 FROM reconciliation_exception e
                WHERE e.settlement_line_id = l.id
                  AND e.kind IN ('MISSING_INTERNALLY', 'AMBIGUOUS_MATCH', 'AMOUNT_MISMATCH',
                                 'DUPLICATE_SETTLEMENT'))
    ) THEN
        RAISE EXCEPTION 'batch % has a line that its run left without an outcome',
                NEW.batch_id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'reconciliation_run_complete';
    END IF;
    RETURN NULL;
END
$$
"""

FUNCTIONS = (
    "settlement_check_terms()",
    "settlement_lock_account(uuid)",
    "settlement_batch_in_order()",
    "settlement_check_new_line()",
    "settlement_check_batch()",
    "settlement_check_match(bigint)",
    "settlement_check_match_row()",
    "settlement_check_fee_line()",
    "settlement_check_outcome()",
    "settlement_check_run()",
)

APPEND_ONLY = (
    "settlement_batch",
    "settlement_line",
    "settlement_match",
    "reconciliation_exception",
    "reconciliation_run",
)
AUDITED = (
    ("settlement_terms", "account_id"),
    ("settlement_batch", "id"),
    ("settlement_line", "id"),
    ("settlement_match", "id"),
    ("reconciliation_exception", "id"),
    ("reconciliation_run", "batch_id"),
)
# Deferred checks: (trigger, table, function).
DEFERRED = (
    ("settlement_batch_totals", "settlement_batch", "settlement_check_batch"),
    ("settlement_match_agreement", "settlement_match", "settlement_check_match_row"),
    ("settlement_match_outcome", "settlement_match", "settlement_check_outcome"),
    ("reconciliation_exception_outcome", "reconciliation_exception", "settlement_check_outcome"),
    ("reconciliation_run_complete", "reconciliation_run", "settlement_check_run"),
    ("journal_line_settlement_fee", "journal_line", "settlement_check_fee_line"),
)
APP_INSERTS = {
    "settlement_batch": (
        "id, account_id, currency, batch_ref, value_date, file_sha256, line_count, net_minor, actor"
    ),
    "settlement_line": ("batch_id, line_number, bank_ref, our_reference, direction, amount_minor"),
    "settlement_match": "settlement_line_id, payment_id, method, fee_minor, fee_entry_id",
    "reconciliation_exception": "kind, batch_id, settlement_line_id, payment_id, evidence",
    "reconciliation_run": "batch_id",
}


def _allow_data_loss() -> bool:
    return context.get_x_argument(as_dictionary=True).get("allow_data_loss") == "true"


def _refuse_data_loss(table: str, where: str = "true") -> None:
    # Lock first, so that no row can be committed between this check and the drop.
    # `table` and `where` are literals from this file, never input.
    op.execute(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE")
    query = f"SELECT EXISTS (SELECT 1 FROM {table} WHERE {where})"  # noqa: S608
    if op.get_bind().exec_driver_sql(query).scalar() and not _allow_data_loss():
        raise RuntimeError(f"{table} has rows; rerun with -x allow_data_loss=true to drop it")


def _replace_state_type(states: str, cast: str) -> None:
    """Recreate `payment_state` with these labels. A new type, not ALTER TYPE ... ADD
    VALUE: an added label cannot be used before its transaction commits, and the whole
    upgrade is one transaction. The CHECK that names states is rebuilt around the change:
    PostgreSQL would rebuild it with the old type's name."""
    op.drop_constraint("ck_payment_transaction_error_matches_state", "payment_transaction")
    op.execute("ALTER TYPE payment_state RENAME TO payment_state_old")
    op.execute(f"CREATE TYPE payment_state AS ENUM ({states})")
    op.execute("ALTER TABLE payment_transaction ALTER COLUMN state DROP DEFAULT")
    op.execute(
        f"ALTER TABLE payment_transaction ALTER COLUMN state TYPE payment_state USING {cast}"
    )
    op.execute("ALTER TABLE payment_transaction ALTER COLUMN state SET DEFAULT 'ACCEPTED'")
    op.execute("DROP TYPE payment_state_old")
    op.create_check_constraint(
        op.f("ck_payment_transaction_error_matches_state"),
        "payment_transaction",
        ERROR_MATCHES_STATE,
    )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")  # alters accounts, payments and the outbox
    _replace_state_type(NEW_STATES, "state::text::payment_state")
    for column in ("debit_account_id", "credit_account_id"):
        op.create_index(
            op.f(f"ix_payment_transaction_{column}"),
            "payment_transaction",
            [column],
            postgresql_where=sa.text(OPEN),
        )

    op.add_column(
        "account",
        sa.Column("settles_externally", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    op.create_check_constraint(
        op.f("ck_account_external_is_asset"), "account", "NOT settles_externally OR type = 'ASSET'"
    )

    op.drop_constraint("ck_outbox_events_topic_known", "outbox_events")
    op.create_check_constraint(op.f("ck_outbox_events_topic_known"), "outbox_events", TOPICS_AFTER)

    op.create_table(
        "settlement_terms",
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("currency", sa.CHAR(3), nullable=False),
        sa.Column("fee_account_id", sa.Uuid(), nullable=False),
        sa.Column("fee_tolerance_minor", sa.BigInteger(), nullable=False),
        sa.Column("settle_within_days", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            f"fee_tolerance_minor >= 0 AND fee_tolerance_minor <= {MAX_AMOUNT}",
            name=op.f("ck_settlement_terms_fee_tolerance_valid"),
        ),
        sa.CheckConstraint(
            "settle_within_days BETWEEN 1 AND 365", name=op.f("ck_settlement_terms_window_valid")
        ),
        sa.CheckConstraint(
            "fee_account_id <> account_id", name=op.f("ck_settlement_terms_fee_account_differs")
        ),
        sa.ForeignKeyConstraint(
            ["account_id", "currency"],
            ["account.id", "account.currency"],
            name=op.f("fk_settlement_terms_account_id_account"),
        ),
        sa.ForeignKeyConstraint(
            ["fee_account_id", "currency"],
            ["account.id", "account.currency"],
            name=op.f("fk_settlement_terms_fee_account_id_account"),
        ),
        sa.PrimaryKeyConstraint("account_id", name=op.f("pk_settlement_terms")),
        sa.UniqueConstraint("account_id", "currency", name=op.f("uq_settlement_terms_account_id")),
    )
    op.create_table(
        "settlement_batch",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("currency", sa.CHAR(3), nullable=False),
        sa.Column("batch_ref", sa.Text(), nullable=False),
        sa.Column("value_date", sa.Date(), nullable=False),
        sa.Column("file_sha256", sa.Text(), nullable=False),
        sa.Column("line_count", sa.Integer(), nullable=False),
        sa.Column("net_minor", sa.BigInteger(), nullable=False),
        sa.Column("actor", sa.Text(), nullable=False),
        sa.Column(
            "created_xact",
            sa.BigInteger(),
            server_default=sa.text("pg_current_xact_id()::text::bigint"),
            nullable=False,
        ),
        sa.Column(
            "imported_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "btrim(batch_ref) <> '' AND char_length(batch_ref) <= 255",
            name=op.f("ck_settlement_batch_batch_ref_valid"),
        ),
        sa.CheckConstraint(
            "file_sha256 ~ '^[0-9a-f]{64}$'", name=op.f("ck_settlement_batch_sha256_format")
        ),
        sa.CheckConstraint(
            "line_count BETWEEN 0 AND 100000", name=op.f("ck_settlement_batch_line_count_valid")
        ),
        sa.CheckConstraint("btrim(actor) <> ''", name=op.f("ck_settlement_batch_actor_not_blank")),
        sa.ForeignKeyConstraint(
            ["account_id", "currency"],
            ["settlement_terms.account_id", "settlement_terms.currency"],
            name=op.f("fk_settlement_batch_account_id_settlement_terms"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_settlement_batch")),
        sa.UniqueConstraint("account_id", "batch_ref", name=op.f("uq_settlement_batch_account_id")),
    )
    op.create_table(
        "settlement_line",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("batch_id", sa.Uuid(), nullable=False),
        sa.Column("line_number", sa.Integer(), nullable=False),
        sa.Column("bank_ref", sa.Text(), nullable=False),
        sa.Column("our_reference", sa.Text(), nullable=True),
        sa.Column("direction", sa.Enum("IN", "OUT", name="settlement_direction"), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("line_number > 0", name=op.f("ck_settlement_line_line_number_positive")),
        sa.CheckConstraint(
            "btrim(bank_ref) <> '' AND char_length(bank_ref) <= 255",
            name=op.f("ck_settlement_line_bank_ref_valid"),
        ),
        sa.CheckConstraint(
            "btrim(our_reference) <> '' AND char_length(our_reference) <= 255",
            name=op.f("ck_settlement_line_our_reference_valid"),
        ),
        sa.CheckConstraint("amount_minor > 0", name=op.f("ck_settlement_line_amount_positive")),
        sa.CheckConstraint(
            f"amount_minor <= {MAX_AMOUNT}", name=op.f("ck_settlement_line_amount_within_limit")
        ),
        sa.ForeignKeyConstraint(
            ["batch_id"],
            ["settlement_batch.id"],
            name=op.f("fk_settlement_line_batch_id_settlement_batch"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_settlement_line")),
        sa.UniqueConstraint("bank_ref", "batch_id", name=op.f("uq_settlement_line_bank_ref")),
        sa.UniqueConstraint("id", "batch_id", name=op.f("uq_settlement_line_id")),
        sa.UniqueConstraint("line_number", "batch_id", name=op.f("uq_settlement_line_line_number")),
    )
    op.create_index(op.f("ix_settlement_line_batch_id"), "settlement_line", ["batch_id"])
    op.create_table(
        "settlement_match",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("settlement_line_id", sa.BigInteger(), nullable=False),
        sa.Column("payment_id", sa.Uuid(), nullable=False),
        sa.Column(
            "method",
            sa.Enum("EXACT", "FEE", "UNREFERENCED", name="settlement_match_method"),
            nullable=False,
        ),
        sa.Column("fee_minor", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("fee_entry_id", sa.Uuid(), nullable=True),
        sa.Column(
            "matched_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint("fee_minor >= 0", name=op.f("ck_settlement_match_fee_not_negative")),
        sa.CheckConstraint(
            "(fee_minor = 0) = (fee_entry_id IS NULL)",
            name=op.f("ck_settlement_match_fee_has_entry"),
        ),
        sa.CheckConstraint(
            "(method = 'FEE') = (fee_minor > 0)", name=op.f("ck_settlement_match_fee_method")
        ),
        sa.ForeignKeyConstraint(
            ["fee_entry_id"],
            ["journal_entry.id"],
            name=op.f("fk_settlement_match_fee_entry_id_journal_entry"),
        ),
        sa.ForeignKeyConstraint(
            ["payment_id"],
            ["payment_transaction.id"],
            name=op.f("fk_settlement_match_payment_id_payment_transaction"),
        ),
        sa.ForeignKeyConstraint(
            ["settlement_line_id"],
            ["settlement_line.id"],
            name=op.f("fk_settlement_match_settlement_line_id_settlement_line"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_settlement_match")),
        sa.UniqueConstraint("fee_entry_id", name=op.f("uq_settlement_match_fee_entry_id")),
        sa.UniqueConstraint("payment_id", name=op.f("uq_settlement_match_payment_id")),
        sa.UniqueConstraint(
            "settlement_line_id", name=op.f("uq_settlement_match_settlement_line_id")
        ),
    )
    op.create_table(
        "reconciliation_exception",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column(
            "kind", sa.Enum(*EXCEPTION_KINDS, name="reconciliation_exception_kind"), nullable=False
        ),
        sa.Column("batch_id", sa.Uuid(), nullable=False),
        sa.Column("settlement_line_id", sa.BigInteger(), nullable=True),
        sa.Column("payment_id", sa.Uuid(), nullable=True),
        sa.Column("evidence", postgresql.JSONB(), nullable=False),
        sa.Column(
            "raised_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(KIND_NAMES, name=op.f("ck_reconciliation_exception_kind_names")),
        sa.CheckConstraint(
            "jsonb_typeof(evidence) = 'object'",
            name=op.f("ck_reconciliation_exception_evidence_is_object"),
        ),
        sa.ForeignKeyConstraint(
            ["batch_id"],
            ["settlement_batch.id"],
            name=op.f("fk_reconciliation_exception_batch_id_settlement_batch"),
        ),
        sa.ForeignKeyConstraint(
            ["payment_id"],
            ["payment_transaction.id"],
            name=op.f("fk_reconciliation_exception_payment_id_payment_transaction"),
        ),
        sa.ForeignKeyConstraint(
            ["settlement_line_id", "batch_id"],
            ["settlement_line.id", "settlement_line.batch_id"],
            name=op.f("fk_reconciliation_exception_settlement_line_id_settlement_line"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_reconciliation_exception")),
        sa.UniqueConstraint(
            "settlement_line_id",
            "kind",
            name=op.f("uq_reconciliation_exception_settlement_line_id"),
        ),
    )
    op.create_index(
        op.f("ix_reconciliation_exception_batch_id"), "reconciliation_exception", ["batch_id"]
    )
    op.create_index(
        op.f("ix_reconciliation_exception_payment_id"),
        "reconciliation_exception",
        ["payment_id", "kind"],
        unique=True,
        postgresql_where=sa.text(ONCE_PER_PAYMENT),
    )
    op.create_table(
        "reconciliation_run",
        sa.Column("batch_id", sa.Uuid(), nullable=False),
        sa.Column(
            "completed_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["batch_id"],
            ["settlement_batch.id"],
            name=op.f("fk_reconciliation_run_batch_id_settlement_batch"),
        ),
        sa.PrimaryKeyConstraint("batch_id", name=op.f("pk_reconciliation_run")),
    )

    for function in (
        CHECK_AGREEMENT,
        GUARD_TRANSITION,
        CHECK_TERMS,
        LOCK_ACCOUNT,
        BATCH_IN_ORDER,
        CHECK_NEW_LINE,
        CHECK_BATCH,
        CHECK_MATCH,
        CHECK_MATCH_ROW,
        CHECK_FEE_LINE,
        CHECK_OUTCOME,
        CHECK_RUN,
    ):
        op.execute(function)
    for signature in FUNCTIONS:
        op.execute(f"REVOKE EXECUTE ON FUNCTION {signature} FROM PUBLIC")

    op.execute(
        "CREATE TRIGGER settlement_terms_accounts BEFORE INSERT OR UPDATE ON settlement_terms "
        "FOR EACH ROW EXECUTE FUNCTION settlement_check_terms()"
    )
    op.execute(
        "CREATE TRIGGER settlement_batch_order BEFORE INSERT ON settlement_batch "
        "FOR EACH ROW EXECUTE FUNCTION settlement_batch_in_order()"
    )
    op.execute(
        "CREATE TRIGGER settlement_line_sealed BEFORE INSERT ON settlement_line "
        "FOR EACH ROW EXECUTE FUNCTION settlement_check_new_line()"
    )
    for name, table, function in DEFERRED:
        op.execute(
            f"CREATE CONSTRAINT TRIGGER {name} AFTER INSERT ON {table} "
            f"DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION {function}()"
        )
    for table in APPEND_ONLY:
        op.execute(
            f"CREATE TRIGGER {table}_immutable BEFORE UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION ledger_refuse_mutation()"
        )
        op.execute(
            f"CREATE TRIGGER {table}_no_truncate BEFORE TRUNCATE ON {table} "
            "FOR EACH STATEMENT EXECUTE FUNCTION ledger_refuse_mutation()"
        )
    for table, key in AUDITED:
        op.execute(
            f"CREATE TRIGGER {table}_audit AFTER INSERT OR UPDATE OR DELETE ON {table} "
            f"FOR EACH ROW EXECUTE FUNCTION audit_row_change('{key}')"
        )
    op.execute(
        "CREATE TRIGGER settlement_batch_outbox AFTER INSERT ON settlement_batch "
        "FOR EACH ROW EXECUTE FUNCTION outbox_emit('settlement.received')"
    )

    op.execute("GRANT INSERT (settles_externally) ON account TO veriledger_app")
    op.execute("GRANT SELECT ON settlement_terms TO veriledger_app")
    for table, columns in APP_INSERTS.items():
        op.execute(f"GRANT SELECT ON {table} TO veriledger_app")
        op.execute(f"GRANT INSERT ({columns}) ON {table} TO veriledger_app")
    op.execute("GRANT EXECUTE ON FUNCTION settlement_lock_account(uuid) TO veriledger_app")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    _refuse_data_loss("settlement_batch")
    _refuse_data_loss("settlement_terms")
    _refuse_data_loss("account", "settles_externally")
    # Payments cannot keep a state that the old type lacks. With the flag, they go back to
    # what M2 called them: posted, and waiting for a settlement nothing records any more.
    _refuse_data_loss("payment_transaction", "state IN ('SETTLED', 'MISMATCHED')")

    op.execute("REVOKE INSERT (settles_externally) ON account FROM veriledger_app")
    op.execute("DROP TRIGGER journal_line_settlement_fee ON journal_line")
    # Their triggers and grants go with them.
    for table in (
        "reconciliation_run",
        "reconciliation_exception",
        "settlement_match",
        "settlement_line",
        "settlement_batch",
        "settlement_terms",
    ):
        op.drop_table(table)
    for signature in FUNCTIONS:
        op.execute(f"DROP FUNCTION {signature}")
    for enum in (
        "reconciliation_exception_kind",
        "settlement_match_method",
        "settlement_direction",
    ):
        op.execute(f"DROP TYPE {enum}")
    op.execute(PREVIOUS_GUARD_TRANSITION)
    op.execute(PREVIOUS_CHECK_AGREEMENT)

    # Events of the dropped topic name batches that no longer exist.
    op.execute("DELETE FROM outbox_events WHERE topic = 'settlement.received'")
    op.drop_constraint("ck_outbox_events_topic_known", "outbox_events")
    op.create_check_constraint(op.f("ck_outbox_events_topic_known"), "outbox_events", TOPICS_BEFORE)

    op.drop_constraint("ck_account_external_is_asset", "account")
    op.drop_column("account", "settles_externally")

    for column in ("credit_account_id", "debit_account_id"):
        op.drop_index(op.f(f"ix_payment_transaction_{column}"), "payment_transaction")
    _replace_state_type(
        OLD_STATES,
        "CASE WHEN state::text IN ('SETTLED', 'MISMATCHED') THEN 'AWAITING_SETTLEMENT' "
        "ELSE state::text END::payment_state",
    )
