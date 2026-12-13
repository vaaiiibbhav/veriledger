"""cases, decisions and approvals, and what an approved decision may do to money

Invariants added, all checked by the database for every writer (ADR-0009):
- every risk flag and every reconciliation exception has exactly one case, opened in
  the transaction that writes it;
- a decision's outcome is one its case's kind allows, and names a payment exactly when
  it is MATCH_PAYMENT (a payment that the case can be settled with);
- a case has at most one final decision: a label, or a proposal approved once. It has
  at most one open proposal, checked while holding a lock on the case;
- a proposal is approved or rejected once, by a client other than the one who made it;
- an approved proposal has exactly its effect (at commit): MATCH_PAYMENT a MANUAL match
  of the case's line and payment, and an entry moving the difference between the bank
  and differences accounts; WRITE_OFF an entry moving the line's amount; REVERSE_PAYMENT
  the reversal of the payment's entry, the payment RETURNED;
- ADR-0008's rules widen only for an approved decision: a line with an exception that
  ends it may also have its MANUAL match; MISMATCHED -> SETTLED and AWAITING_SETTLEMENT
  -> RETURNED; a MANUAL match need not agree on amount;
- cases, decisions and approvals are append-only and audited;
- API keys may also hold the scopes cases:read and cases:write.

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-13
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

revision: str = "0013"
down_revision: str | Sequence[str] | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_STATES = "'ACCEPTED', 'AWAITING_SETTLEMENT', 'SETTLED', 'MISMATCHED', 'REJECTED', 'FAILED'"
NEW_STATES = (
    "'ACCEPTED', 'AWAITING_SETTLEMENT', 'SETTLED', 'MISMATCHED', 'RETURNED', 'REJECTED', 'FAILED'"
)
ERROR_MATCHES_STATE = "(state IN ('REJECTED', 'FAILED')) = (error_code IS NOT NULL)"
OPEN = "state IN ('ACCEPTED', 'AWAITING_SETTLEMENT')"
OLD_METHODS = "'EXACT', 'FEE', 'UNREFERENCED'"
NEW_METHODS = "'EXACT', 'FEE', 'UNREFERENCED', 'MANUAL'"
FEE_METHOD = "(method = 'FEE') = (fee_minor > 0)"
LABELS = "outcome IN ('FALSE_POSITIVE', 'CONFIRMED', 'ACKNOWLEDGED')"
OLD_SCOPES = "cardinality(scopes) > 0 AND scopes <@ ARRAY['read', 'transactions:write']::text[]"
NEW_SCOPES = (
    "cardinality(scopes) > 0 AND scopes <@ "
    "ARRAY['read', 'transactions:write', 'cases:read', 'cases:write']::text[]"
)
CASE_SCOPES = "ARRAY['cases:read', 'cases:write']::text[]"

# --- payments ------------------------------------------------------------------------

# Revision 0012's function, widened: a payment may also be RETURNED, and an approved
# MATCH_PAYMENT resolves an AMOUNT_MISMATCH.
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
    v_resolved boolean;
    v_returned boolean;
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

    IF v_found <> (v_payment.state IN ('AWAITING_SETTLEMENT', 'SETTLED', 'MISMATCHED',
                                       'RETURNED')) THEN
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
    v_resolved := EXISTS (
        SELECT 1 FROM reconciliation_exception x
          JOIN review_case c ON c.exception_id = x.id
          JOIN case_decision d ON d.case_id = c.id AND d.outcome = 'MATCH_PAYMENT'
          JOIN case_approval a ON a.decision_id = d.id AND a.verdict = 'APPROVED'
         WHERE x.payment_id = p_payment_id AND x.kind = 'AMOUNT_MISMATCH'
    );
    v_returned := EXISTS (
        SELECT 1 FROM reconciliation_exception x
          JOIN review_case c ON c.exception_id = x.id
          JOIN case_decision d ON d.case_id = c.id AND d.outcome = 'REVERSE_PAYMENT'
          JOIN case_approval a ON a.decision_id = d.id AND a.verdict = 'APPROVED'
         WHERE x.payment_id = p_payment_id AND x.kind = 'MISSING_IN_SETTLEMENT'
    ) AND EXISTS (
        SELECT 1 FROM journal_entry e JOIN journal_entry r ON r.reverses_entry_id = e.id
         WHERE e.transaction_id = p_payment_id AND e.reverses_entry_id IS NULL
    );
    IF NOT (CASE v_payment.state
        WHEN 'AWAITING_SETTLEMENT' THEN v_external AND NOT v_matched AND NOT v_mismatched
        WHEN 'SETTLED' THEN v_matched = v_external AND (NOT v_mismatched OR v_resolved)
        WHEN 'MISMATCHED' THEN v_external AND v_mismatched AND NOT v_resolved
                               AND NOT v_matched
        WHEN 'RETURNED' THEN v_external AND v_returned AND NOT v_matched
                             AND NOT v_mismatched
        ELSE NOT v_matched AND NOT v_mismatched
    END) THEN
        RAISE EXCEPTION 'payment % is % but its settlement says otherwise',
                p_payment_id, v_payment.state
            USING ERRCODE = 'check_violation', CONSTRAINT = 'payment_settlement_agreement';
    END IF;
END
$$
"""

# Revision 0012's function, verbatim.
PREVIOUS_CHECK_AGREEMENT = """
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

# Revision 0012's function, widened by the two moves an approved decision makes.
GUARD_TRANSITION = """
CREATE OR REPLACE FUNCTION payment_guard_transition() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    IF to_jsonb(NEW) - 'state' - 'error_code' = to_jsonb(OLD) - 'state' - 'error_code'
       AND ((OLD.state = 'ACCEPTED'
             AND NEW.state IN ('AWAITING_SETTLEMENT', 'SETTLED', 'REJECTED', 'FAILED'))
            OR (OLD.state = 'AWAITING_SETTLEMENT'
                AND NEW.state IN ('SETTLED', 'MISMATCHED', 'RETURNED'))
            OR (OLD.state = 'MISMATCHED' AND NEW.state = 'SETTLED'))
    THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'payment % cannot change this way from state %', OLD.id, OLD.state
        USING ERRCODE = 'check_violation', CONSTRAINT = 'payment_transition';
END
$$
"""

# Revision 0012's function, verbatim.
PREVIOUS_GUARD_TRANSITION = """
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

# --- settlement ----------------------------------------------------------------------

# Revision 0012's function, and the differences account, when named, is an internal
# EXPENSE account too, and may go negative: a difference can be in our favour.
CHECK_TERMS = """
CREATE OR REPLACE FUNCTION settlement_check_terms() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM account WHERE id = NEW.account_id AND settles_externally)
       OR NOT EXISTS (
           SELECT 1 FROM account
            WHERE id = NEW.fee_account_id AND type = 'EXPENSE' AND NOT settles_externally
       )
       OR (NEW.difference_account_id IS NOT NULL AND NOT EXISTS (
           SELECT 1 FROM account
            WHERE id = NEW.difference_account_id AND type = 'EXPENSE'
              AND NOT settles_externally AND allow_negative
       )) THEN
        RAISE EXCEPTION 'settlement terms need an external account and EXPENSE fee and '
                        'differences accounts'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'settlement_terms_accounts';
    END IF;
    RETURN NEW;
END
$$
"""

# Revision 0012's function, verbatim but for CREATE OR REPLACE.
PREVIOUS_CHECK_TERMS = """
CREATE OR REPLACE FUNCTION settlement_check_terms() RETURNS trigger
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

# Revision 0012's function, and a MANUAL match: it needs the approved MATCH_PAYMENT that
# names its line and payment, and its amount may differ, since that approval's entry
# carries the difference.
CHECK_MATCH = """
CREATE OR REPLACE FUNCTION settlement_check_match(p_match_id bigint) RETURNS void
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
       OR (v.method <> 'MANUAL' AND v.line_minor <> (
               CASE v.direction WHEN 'IN' THEN v_payment.amount_minor - v.fee_minor
                                ELSE v_payment.amount_minor + v.fee_minor END))
       OR v.fee_minor > v.fee_tolerance_minor
       OR (v.method IN ('EXACT', 'FEE') AND v.our_reference IS DISTINCT FROM v_payment.id::text)
       OR (v.method = 'MANUAL' AND NOT EXISTS (
               SELECT 1 FROM reconciliation_exception x
                 JOIN review_case c ON c.exception_id = x.id
                 JOIN case_decision d ON d.case_id = c.id AND d.outcome = 'MATCH_PAYMENT'
                 JOIN case_approval a ON a.decision_id = d.id AND a.verdict = 'APPROVED'
                WHERE x.settlement_line_id = v.settlement_line_id
                  AND d.payment_id = v.payment_id))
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

# Revision 0012's function, verbatim but for CREATE OR REPLACE.
PREVIOUS_CHECK_MATCH = """
CREATE OR REPLACE FUNCTION settlement_check_match(p_match_id bigint) RETURNS void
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

# Revision 0012's function, and a line may end with an exception and then its MANUAL
# match, but with nothing else.
CHECK_OUTCOME = """
CREATE OR REPLACE FUNCTION settlement_check_outcome() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_matches bigint;
    v_manual bigint;
    v_endings bigint;
BEGIN
    IF NEW.settlement_line_id IS NOT NULL THEN
        SELECT count(*), count(*) FILTER (WHERE method = 'MANUAL') INTO v_matches, v_manual
          FROM settlement_match WHERE settlement_line_id = NEW.settlement_line_id;
        SELECT count(*) INTO v_endings
          FROM reconciliation_exception
         WHERE settlement_line_id = NEW.settlement_line_id
           AND kind IN ('MISSING_INTERNALLY', 'AMBIGUOUS_MATCH', 'AMOUNT_MISMATCH',
                        'DUPLICATE_SETTLEMENT');
        IF (v_manual = 0 AND v_matches + v_endings > 1)
           OR (v_manual > 0 AND (v_matches > 1 OR v_endings <> 1))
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

# Revision 0012's function, verbatim but for CREATE OR REPLACE.
PREVIOUS_CHECK_OUTCOME = """
CREATE OR REPLACE FUNCTION settlement_check_outcome() RETURNS trigger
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

# --- cases ---------------------------------------------------------------------------

OPEN_CASE = """
CREATE FUNCTION case_open() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    IF TG_TABLE_NAME = 'reconciliation_anomalies' THEN
        INSERT INTO review_case (anomaly_id) VALUES (NEW.id);
    ELSE
        INSERT INTO review_case (exception_id) VALUES (NEW.id);
    END IF;
    RETURN NULL;
END
$$
"""

# The lock that orders the decisions on one case. Locks in one statement; the callers
# read in later ones, so they see what an earlier holder committed.
LOCK_CASE = """
CREATE FUNCTION case_lock(p_case_id bigint) RETURNS void
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    -- A fixed snapshot would read past what the lock holder committed.
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'case decisions require READ COMMITTED isolation'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'case_isolation_level';
    END IF;
    PERFORM 1 FROM review_case WHERE id = p_case_id FOR NO KEY UPDATE;
END
$$
"""

# The outcomes each kind of case allows, and the payment a MATCH_PAYMENT may name. Then,
# under the case's lock: nothing final yet, and no other proposal waiting.
CHECK_DECISION = """
CREATE FUNCTION case_check_decision() RETURNS trigger
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_case review_case%ROWTYPE;
    v_exception reconciliation_exception%ROWTYPE;
    v_kind text;
    v_allowed boolean;
    v_line settlement_line%ROWTYPE;
    v_account uuid;
    v_payable boolean;
    v_open boolean;
BEGIN
    PERFORM case_lock(NEW.case_id);
    SELECT * INTO v_case FROM review_case WHERE id = NEW.case_id;
    IF v_case.anomaly_id IS NOT NULL THEN
        v_kind := 'RISK_FLAG';
    ELSE
        SELECT * INTO v_exception FROM reconciliation_exception WHERE id = v_case.exception_id;
        v_kind := v_exception.kind::text;
        SELECT * INTO v_line FROM settlement_line WHERE id = v_exception.settlement_line_id;
        SELECT account_id INTO v_account FROM settlement_batch WHERE id = v_exception.batch_id;
    END IF;

    -- A payment the line can settle: on the batch's account in the line's direction,
    -- not reversed, and still waiting (or mismatched, for its own mismatch).
    v_payable := EXISTS (
        SELECT 1 FROM payment_transaction p
         WHERE p.id = NEW.payment_id
           AND p.state::text = CASE v_kind WHEN 'AMOUNT_MISMATCH' THEN 'MISMATCHED'
                                           ELSE 'AWAITING_SETTLEMENT' END
           AND ((v_line.direction = 'IN' AND p.debit_account_id = v_account)
                OR (v_line.direction = 'OUT' AND p.credit_account_id = v_account))
           AND NOT EXISTS (
               SELECT 1 FROM journal_entry e JOIN journal_entry r ON r.reverses_entry_id = e.id
                WHERE e.transaction_id = p.id)
    );
    -- The exception's own payment, still waiting and not reversed.
    v_open := EXISTS (
        SELECT 1 FROM payment_transaction p
         WHERE p.id = v_exception.payment_id AND p.state = 'AWAITING_SETTLEMENT'
           AND NOT EXISTS (
               SELECT 1 FROM journal_entry e JOIN journal_entry r ON r.reverses_entry_id = e.id
                WHERE e.transaction_id = p.id)
    );

    v_allowed := CASE v_kind
        WHEN 'RISK_FLAG' THEN NEW.outcome IN ('FALSE_POSITIVE', 'CONFIRMED')
        WHEN 'LATE_SETTLEMENT' THEN NEW.outcome = 'ACKNOWLEDGED'
        WHEN 'AMOUNT_MISMATCH' THEN NEW.outcome = 'MATCH_PAYMENT'
            AND NEW.payment_id = v_exception.payment_id AND v_payable
        WHEN 'AMBIGUOUS_MATCH' THEN NEW.outcome = 'WRITE_OFF'
            OR (NEW.outcome = 'MATCH_PAYMENT' AND v_payable
                AND v_exception.evidence -> 'candidates' ? NEW.payment_id::text)
        WHEN 'MISSING_INTERNALLY' THEN NEW.outcome = 'WRITE_OFF'
            OR (NEW.outcome = 'MATCH_PAYMENT' AND v_payable)
        WHEN 'DUPLICATE_SETTLEMENT' THEN NEW.outcome = 'WRITE_OFF'
        WHEN 'MISSING_IN_SETTLEMENT' THEN NEW.outcome = 'REVERSE_PAYMENT' AND v_open
        ELSE false
    END;
    IF NOT coalesce(v_allowed, false) THEN
        RAISE EXCEPTION 'a % case cannot be decided %', v_kind, NEW.outcome
            USING ERRCODE = 'check_violation', CONSTRAINT = 'case_outcome';
    END IF;

    IF EXISTS (
        SELECT 1 FROM case_decision d
         WHERE d.case_id = NEW.case_id
           AND (d.outcome IN ('FALSE_POSITIVE', 'CONFIRMED', 'ACKNOWLEDGED')
                OR EXISTS (SELECT 1 FROM case_approval a
                            WHERE a.decision_id = d.id AND a.verdict = 'APPROVED'))
    ) THEN
        RAISE EXCEPTION 'case % is already decided', NEW.case_id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'case_decided';
    END IF;
    IF EXISTS (
        SELECT 1 FROM case_decision d
         WHERE d.case_id = NEW.case_id
           AND d.outcome IN ('MATCH_PAYMENT', 'WRITE_OFF', 'REVERSE_PAYMENT')
           AND NOT EXISTS (SELECT 1 FROM case_approval a WHERE a.decision_id = d.id)
    ) THEN
        RAISE EXCEPTION 'case % has a proposal waiting for approval', NEW.case_id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'case_open_proposal';
    END IF;
    RETURN NEW;
END
$$
"""

# Only a proposal is approved, and never by the client who made it.
CHECK_APPROVAL = """
CREATE FUNCTION case_check_approval() RETURNS trigger
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_decision case_decision%ROWTYPE;
BEGIN
    PERFORM case_lock(NEW.case_id);
    SELECT * INTO v_decision FROM case_decision WHERE id = NEW.decision_id;
    IF v_decision.outcome NOT IN ('MATCH_PAYMENT', 'WRITE_OFF', 'REVERSE_PAYMENT') THEN
        RAISE EXCEPTION 'decision % moves no money and needs no approval', NEW.decision_id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'case_approval_target';
    END IF;
    IF NEW.approved_by = v_decision.decided_by THEN
        RAISE EXCEPTION 'decision % needs a second person', NEW.decision_id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'case_second_person';
    END IF;
    RETURN NEW;
END
$$
"""

# An approved proposal has exactly its effect. The difference is what the bank moved
# minus what the payment moved, as a debit of the bank account.
CHECK_EFFECT = """
CREATE FUNCTION case_check_effect(p_approval_id bigint) RETURNS void
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v record;
    v_payment payment_transaction%ROWTYPE;
    v_bank_debit bigint;
    v_ok boolean;
BEGIN
    SELECT a.verdict, a.entry_id, d.outcome, d.payment_id AS chosen,
           x.payment_id AS named, x.settlement_line_id, l.direction, l.amount_minor AS line_minor,
           b.account_id AS bank, b.currency, t.difference_account_id
      INTO v
      FROM case_approval a
      JOIN case_decision d ON d.id = a.decision_id
      JOIN review_case c ON c.id = d.case_id
      JOIN reconciliation_exception x ON x.id = c.exception_id
      LEFT JOIN settlement_line l ON l.id = x.settlement_line_id
      JOIN settlement_batch b ON b.id = x.batch_id
      JOIN settlement_terms t ON t.account_id = b.account_id
     WHERE a.id = p_approval_id;

    IF v.verdict = 'REJECTED' THEN
        v_ok := v.entry_id IS NULL;
    ELSIF v.outcome = 'REVERSE_PAYMENT' THEN
        SELECT * INTO v_payment FROM payment_transaction WHERE id = v.named;
        v_ok := v_payment.state = 'RETURNED' AND EXISTS (
            SELECT 1 FROM journal_entry r JOIN journal_entry e ON e.id = r.reverses_entry_id
             WHERE r.id = v.entry_id AND e.transaction_id = v.named
               AND e.reverses_entry_id IS NULL);
    ELSE
        IF v.outcome = 'MATCH_PAYMENT' THEN
            SELECT * INTO v_payment FROM payment_transaction WHERE id = v.chosen;
            v_bank_debit := CASE v.direction WHEN 'IN' THEN v.line_minor - v_payment.amount_minor
                                             ELSE v_payment.amount_minor - v.line_minor END;
            v_ok := v_payment.state = 'SETTLED' AND EXISTS (
                SELECT 1 FROM settlement_match
                 WHERE settlement_line_id = v.settlement_line_id AND payment_id = v.chosen
                   AND method = 'MANUAL');
        ELSE  -- WRITE_OFF: the whole line, and no match of it
            v_bank_debit := CASE v.direction WHEN 'IN' THEN v.line_minor
                                             ELSE -v.line_minor END;
            v_ok := NOT EXISTS (
                SELECT 1 FROM settlement_match WHERE settlement_line_id = v.settlement_line_id);
        END IF;
        IF v_bank_debit = 0 THEN
            v_ok := v_ok AND v.entry_id IS NULL;
        ELSE
            v_ok := v_ok AND v.difference_account_id IS NOT NULL AND EXISTS (
                SELECT 1 FROM journal_entry
                 WHERE id = v.entry_id AND transaction_id IS NULL AND reverses_entry_id IS NULL
            ) AND NOT EXISTS (
                WITH actual AS (
                    SELECT account_id, currency, amount_minor, direction
                      FROM journal_line WHERE entry_id = v.entry_id
                ), wanted (account_id, currency, amount_minor, direction) AS (
                    VALUES (v.bank, v.currency, abs(v_bank_debit),
                            (CASE WHEN v_bank_debit > 0 THEN 'DEBIT' ELSE 'CREDIT' END)
                                ::line_direction),
                           (v.difference_account_id, v.currency, abs(v_bank_debit),
                            (CASE WHEN v_bank_debit > 0 THEN 'CREDIT' ELSE 'DEBIT' END)
                                ::line_direction)
                )
                (SELECT * FROM actual EXCEPT ALL SELECT * FROM wanted)
                UNION ALL
                (SELECT * FROM wanted EXCEPT ALL SELECT * FROM actual)
            );
        END IF;
    END IF;

    IF NOT coalesce(v_ok, false) THEN
        RAISE EXCEPTION 'approval % does not have the effect its decision says', p_approval_id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'case_approval_effect';
    END IF;
END
$$
"""

CHECK_EFFECT_ROW = """
CREATE FUNCTION case_check_effect_row() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    PERFORM case_check_effect(NEW.id);
    RETURN NULL;
END
$$
"""

# An approval's entry could gain lines after the approval was checked early (SET
# CONSTRAINTS ... IMMEDIATE), so new lines check it again.
CHECK_EFFECT_LINE = """
CREATE FUNCTION case_check_effect_line() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_approval_id bigint;
BEGIN
    SELECT id INTO v_approval_id FROM case_approval WHERE entry_id = NEW.entry_id;
    IF FOUND THEN
        PERFORM case_check_effect(v_approval_id);
    END IF;
    RETURN NULL;
END
$$
"""

# Open until decided; a MISSING_IN_SETTLEMENT case also closes when a file settles its
# payment. Derived, never stored.
STATUS_VIEW = """
CREATE VIEW review_case_status AS
SELECT c.id AS case_id,
       c.anomaly_id,
       c.exception_id,
       CASE WHEN c.anomaly_id IS NOT NULL THEN 'RISK_FLAG' ELSE x.kind::text END AS kind,
       coalesce(x.payment_id, e.transaction_id) AS payment_id,
       c.opened_at,
       final.id AS decision_id,
       CASE WHEN final.id IS NOT NULL THEN 'DECIDED'
            WHEN x.kind = 'MISSING_IN_SETTLEMENT' AND p.state = 'SETTLED' THEN 'SETTLED'
            ELSE 'OPEN' END AS status
  FROM review_case c
  LEFT JOIN reconciliation_anomalies f ON f.id = c.anomaly_id
  LEFT JOIN journal_entry e ON e.id = f.entry_id
  LEFT JOIN reconciliation_exception x ON x.id = c.exception_id
  LEFT JOIN payment_transaction p ON p.id = x.payment_id
  LEFT JOIN LATERAL (
      SELECT d.id FROM case_decision d
       WHERE d.case_id = c.id
         AND (d.outcome IN ('FALSE_POSITIVE', 'CONFIRMED', 'ACKNOWLEDGED')
              OR EXISTS (SELECT 1 FROM case_approval a
                          WHERE a.decision_id = d.id AND a.verdict = 'APPROVED'))
  ) final ON true
"""

FUNCTIONS = (
    "case_open()",
    "case_lock(bigint)",
    "case_check_decision()",
    "case_check_approval()",
    "case_check_effect(bigint)",
    "case_check_effect_row()",
    "case_check_effect_line()",
)
APPEND_ONLY = ("review_case", "case_decision", "case_approval")
APP_INSERTS = {
    "case_decision": (
        "case_id, outcome, payment_id, reason, decided_by, idempotency_key, fingerprint"
    ),
    "case_approval": (
        "decision_id, case_id, verdict, reason, approved_by, idempotency_key, fingerprint, entry_id"
    ),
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
    """Recreate `payment_state` with these labels, as revision 0012 does, around the CHECK
    and the partial indexes that name states."""
    for column in ("debit_account_id", "credit_account_id"):
        op.drop_index(op.f(f"ix_payment_transaction_{column}"), "payment_transaction")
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
    for column in ("debit_account_id", "credit_account_id"):
        op.create_index(
            op.f(f"ix_payment_transaction_{column}"),
            "payment_transaction",
            [column],
            postgresql_where=sa.text(OPEN),
        )


def _replace_method_type(methods: str) -> None:
    op.drop_constraint("ck_settlement_match_fee_method", "settlement_match")
    op.execute("ALTER TYPE settlement_match_method RENAME TO settlement_match_method_old")
    op.execute(f"CREATE TYPE settlement_match_method AS ENUM ({methods})")
    op.execute(
        "ALTER TABLE settlement_match ALTER COLUMN method TYPE settlement_match_method "
        "USING method::text::settlement_match_method"
    )
    op.execute("DROP TYPE settlement_match_method_old")
    op.create_check_constraint(
        op.f("ck_settlement_match_fee_method"), "settlement_match", FEE_METHOD
    )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")  # alters payments, matches, terms and keys
    op.drop_constraint("ck_api_key_scopes_valid", "api_key")
    op.create_check_constraint(op.f("ck_api_key_scopes_valid"), "api_key", NEW_SCOPES)
    _replace_state_type(NEW_STATES, "state::text::payment_state")
    _replace_method_type(NEW_METHODS)

    op.add_column("settlement_terms", sa.Column("difference_account_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        op.f("fk_settlement_terms_difference_account_id_account"),
        "settlement_terms",
        "account",
        ["difference_account_id", "currency"],
        ["id", "currency"],
    )
    op.create_check_constraint(
        op.f("ck_settlement_terms_difference_account_differs"),
        "settlement_terms",
        "difference_account_id <> account_id",
    )

    case_outcome = sa.Enum(
        "FALSE_POSITIVE", "CONFIRMED", "ACKNOWLEDGED", "MATCH_PAYMENT", "WRITE_OFF",
        "REVERSE_PAYMENT", name="case_outcome",
    )  # fmt: skip
    verdict = sa.Enum("APPROVED", "REJECTED", name="approval_verdict")

    op.create_table(
        "review_case",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("anomaly_id", sa.BigInteger(), nullable=True),
        sa.Column("exception_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "opened_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "(anomaly_id IS NULL) <> (exception_id IS NULL)",
            name=op.f("ck_review_case_one_subject"),
        ),
        sa.ForeignKeyConstraint(
            ["anomaly_id"],
            ["reconciliation_anomalies.id"],
            name=op.f("fk_review_case_anomaly_id_reconciliation_anomalies"),
        ),
        sa.ForeignKeyConstraint(
            ["exception_id"],
            ["reconciliation_exception.id"],
            name=op.f("fk_review_case_exception_id_reconciliation_exception"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_review_case")),
        sa.UniqueConstraint("anomaly_id", name=op.f("uq_review_case_anomaly_id")),
        sa.UniqueConstraint("exception_id", name=op.f("uq_review_case_exception_id")),
    )
    op.create_table(
        "case_decision",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("case_id", sa.BigInteger(), nullable=False),
        sa.Column("outcome", case_outcome, nullable=False),
        sa.Column("payment_id", sa.Uuid(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("decided_by", sa.Text(), nullable=False),
        sa.Column("idempotency_key", sa.Text(), nullable=False),
        sa.Column("fingerprint", sa.CHAR(64), nullable=False),
        sa.Column(
            "decided_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "(payment_id IS NOT NULL) = (outcome = 'MATCH_PAYMENT')",
            name=op.f("ck_case_decision_payment_named"),
        ),
        sa.CheckConstraint(
            "char_length(reason) BETWEEN 1 AND 1000", name=op.f("ck_case_decision_reason_length")
        ),
        sa.CheckConstraint(
            "char_length(decided_by) BETWEEN 1 AND 255 "
            "AND char_length(idempotency_key) BETWEEN 1 AND 255",
            name=op.f("ck_case_decision_names_length"),
        ),
        sa.ForeignKeyConstraint(
            ["case_id"], ["review_case.id"], name=op.f("fk_case_decision_case_id_review_case")
        ),
        sa.ForeignKeyConstraint(
            ["payment_id"],
            ["payment_transaction.id"],
            name=op.f("fk_case_decision_payment_id_payment_transaction"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_case_decision")),
        sa.UniqueConstraint("id", "case_id", name=op.f("uq_case_decision_id")),
        sa.UniqueConstraint(
            "decided_by", "idempotency_key", name=op.f("uq_case_decision_decided_by")
        ),
    )
    op.create_index(
        op.f("ix_case_decision_case_id"),
        "case_decision",
        ["case_id"],
        unique=True,
        postgresql_where=sa.text(LABELS),
    )
    op.create_table(
        "case_approval",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("decision_id", sa.BigInteger(), nullable=False),
        sa.Column("case_id", sa.BigInteger(), nullable=False),
        sa.Column("verdict", verdict, nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("approved_by", sa.Text(), nullable=False),
        sa.Column("idempotency_key", sa.Text(), nullable=False),
        sa.Column("fingerprint", sa.CHAR(64), nullable=False),
        sa.Column("entry_id", sa.Uuid(), nullable=True),
        sa.Column(
            "approved_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "verdict = 'APPROVED' OR entry_id IS NULL",
            name=op.f("ck_case_approval_entry_if_approved"),
        ),
        sa.CheckConstraint(
            "char_length(reason) BETWEEN 1 AND 1000", name=op.f("ck_case_approval_reason_length")
        ),
        sa.CheckConstraint(
            "char_length(approved_by) BETWEEN 1 AND 255 "
            "AND char_length(idempotency_key) BETWEEN 1 AND 255",
            name=op.f("ck_case_approval_names_length"),
        ),
        sa.ForeignKeyConstraint(
            ["decision_id", "case_id"],
            ["case_decision.id", "case_decision.case_id"],
            name=op.f("fk_case_approval_decision_id_case_decision"),
        ),
        sa.ForeignKeyConstraint(
            ["entry_id"], ["journal_entry.id"], name=op.f("fk_case_approval_entry_id_journal_entry")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_case_approval")),
        sa.UniqueConstraint("decision_id", name=op.f("uq_case_approval_decision_id")),
        sa.UniqueConstraint("entry_id", name=op.f("uq_case_approval_entry_id")),
        sa.UniqueConstraint(
            "approved_by", "idempotency_key", name=op.f("uq_case_approval_approved_by")
        ),
    )
    op.create_index(
        op.f("ix_case_approval_case_id"),
        "case_approval",
        ["case_id"],
        unique=True,
        postgresql_where=sa.text("verdict = 'APPROVED'"),
    )

    for function in (
        CHECK_AGREEMENT,
        GUARD_TRANSITION,
        CHECK_TERMS,
        CHECK_MATCH,
        CHECK_OUTCOME,
        OPEN_CASE,
        LOCK_CASE,
        CHECK_DECISION,
        CHECK_APPROVAL,
        CHECK_EFFECT,
        CHECK_EFFECT_ROW,
        CHECK_EFFECT_LINE,
    ):
        op.execute(function)
    for signature in FUNCTIONS:
        op.execute(f"REVOKE EXECUTE ON FUNCTION {signature} FROM PUBLIC")
    op.execute(STATUS_VIEW)

    # Flags and exceptions raised before this revision get their cases too.
    op.execute(
        "INSERT INTO review_case (anomaly_id) SELECT id FROM reconciliation_anomalies ORDER BY id"
    )
    op.execute(
        "INSERT INTO review_case (exception_id) SELECT id FROM reconciliation_exception ORDER BY id"
    )
    for table in ("reconciliation_anomalies", "reconciliation_exception"):
        op.execute(
            f"CREATE TRIGGER {table}_case AFTER INSERT ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION case_open()"
        )
    op.execute(
        "CREATE TRIGGER case_decision_allowed BEFORE INSERT ON case_decision "
        "FOR EACH ROW EXECUTE FUNCTION case_check_decision()"
    )
    op.execute(
        "CREATE TRIGGER case_approval_allowed BEFORE INSERT ON case_approval "
        "FOR EACH ROW EXECUTE FUNCTION case_check_approval()"
    )
    op.execute(
        "CREATE CONSTRAINT TRIGGER case_approval_effect AFTER INSERT ON case_approval "
        "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION case_check_effect_row()"
    )
    op.execute(
        "CREATE CONSTRAINT TRIGGER journal_line_case_effect AFTER INSERT ON journal_line "
        "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION case_check_effect_line()"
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
        op.execute(
            f"CREATE TRIGGER {table}_audit AFTER INSERT OR UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION audit_row_change('id')"
        )

    op.execute("GRANT SELECT ON review_case, review_case_status TO veriledger_app")
    for table, columns in APP_INSERTS.items():
        op.execute(f"GRANT SELECT ON {table} TO veriledger_app")
        op.execute(f"GRANT INSERT ({columns}) ON {table} TO veriledger_app")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    # A RETURNED payment or a MANUAL match exists only beside an approved decision, so
    # this guard covers them. With the flag, they go back to what M3 called them: the
    # payment waiting again, and the line left with its exception alone.
    _refuse_data_loss("case_decision")
    _refuse_data_loss("settlement_terms", "difference_account_id IS NOT NULL")
    _refuse_data_loss("api_key", f"scopes && {CASE_SCOPES}")
    # With the flag, keys lose the case scopes, and a key that had nothing else goes.
    op.execute(f"DELETE FROM api_key WHERE scopes <@ {CASE_SCOPES}")  # noqa: S608 literal
    op.execute(
        "UPDATE api_key SET scopes = array_remove(array_remove(scopes, 'cases:read'), "
        "'cases:write')"
    )
    op.drop_constraint("ck_api_key_scopes_valid", "api_key")
    op.create_check_constraint(op.f("ck_api_key_scopes_valid"), "api_key", OLD_SCOPES)

    op.execute("DROP TRIGGER journal_line_case_effect ON journal_line")
    for table in ("reconciliation_anomalies", "reconciliation_exception"):
        op.execute(f"DROP TRIGGER {table}_case ON {table}")
    op.execute("DROP VIEW review_case_status")
    # Their triggers and grants go with them.
    for table in ("case_approval", "case_decision", "review_case"):
        op.drop_table(table)
    for signature in FUNCTIONS:
        op.execute(f"DROP FUNCTION {signature}")
    for enum in ("approval_verdict", "case_outcome"):
        op.execute(f"DROP TYPE {enum}")

    for function in (
        PREVIOUS_CHECK_OUTCOME,
        PREVIOUS_CHECK_MATCH,
        PREVIOUS_CHECK_TERMS,
        PREVIOUS_GUARD_TRANSITION,
        PREVIOUS_CHECK_AGREEMENT,
    ):
        op.execute(function)

    op.drop_constraint("ck_settlement_terms_difference_account_differs", "settlement_terms")
    op.drop_constraint("fk_settlement_terms_difference_account_id_account", "settlement_terms")
    op.drop_column("settlement_terms", "difference_account_id")

    # Only with the flag: a person's matches go, and their payments go back to what the
    # file made them. The guards would refuse both; M3's checks, restored above, run on
    # the payments before the guards come back.
    op.execute("ALTER TABLE payment_transaction DISABLE TRIGGER payment_transaction_transition")
    op.execute("ALTER TABLE settlement_match DISABLE TRIGGER settlement_match_immutable")
    op.execute(
        "WITH gone AS (DELETE FROM settlement_match WHERE method = 'MANUAL' "
        "RETURNING payment_id) "
        "UPDATE payment_transaction p SET state = CASE WHEN EXISTS ("
        " SELECT 1 FROM reconciliation_exception x "
        " WHERE x.payment_id = p.id AND x.kind = 'AMOUNT_MISMATCH') "
        "THEN 'MISMATCHED'::payment_state ELSE 'AWAITING_SETTLEMENT'::payment_state END "
        "WHERE id IN (SELECT payment_id FROM gone)"
    )
    op.execute("SET CONSTRAINTS ALL IMMEDIATE")
    op.execute("ALTER TABLE settlement_match ENABLE TRIGGER settlement_match_immutable")
    op.execute("ALTER TABLE payment_transaction ENABLE TRIGGER payment_transaction_transition")
    _replace_method_type(OLD_METHODS)
    _replace_state_type(
        OLD_STATES,
        "CASE WHEN state::text = 'RETURNED' THEN 'AWAITING_SETTLEMENT' "
        "ELSE state::text END::payment_state",
    )
