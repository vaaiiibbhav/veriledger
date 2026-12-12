"""Importing settlement files and reconciling them with payments (ADR-0008).

An import and a run each lock the account's settlement terms first, so the work for one
bank account goes one batch at a time. The database checks every result at commit: a
mistake here fails the run rather than settling money wrongly.
"""

import logging
from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import Connection, Engine, Row, insert, text

from veriledger.audit import set_actor
from veriledger.events.consumer import Subscription
from veriledger.events.models import Topic
from veriledger.ledger import errors
from veriledger.ledger.money import Money
from veriledger.ledger.service import credit, debit, domain_errors, post_entry_in
from veriledger.reconciliation.models import SettlementBatch, SettlementLine
from veriledger.reconciliation.parsing import parse

log = logging.getLogger(__name__)

SYSTEM_CLIENT = "system:reconciliation"  # API keys cannot use the `system:` prefix

LOCK = text("SELECT settlement_lock_account(:account)")
TERMS = text(
    "SELECT currency, fee_account_id, fee_tolerance_minor, settle_within_days "
    "FROM settlement_terms WHERE account_id = :account"
)
EXISTING_BATCH = text(
    "SELECT id, file_sha256 FROM settlement_batch WHERE account_id = :account AND batch_ref = :ref"
)


@dataclass(frozen=True)
class ImportResult:
    batch_id: UUID
    created: bool  # False when this file was already imported


def import_batch(
    engine: Engine,
    *,
    account_id: UUID,
    batch_ref: str,
    value_date: date,
    data: bytes,
    actor: str,
) -> ImportResult:
    """Store a bank's file for one account and value date. Importing it again does
    nothing. Reconciliation follows through the outbox."""
    with domain_errors(), engine.begin() as conn:
        set_actor(conn, actor)
        if not conn.execute(LOCK, {"account": account_id}).scalar_one():
            raise errors.NoSettlementTermsError
        terms = conn.execute(TERMS, {"account": account_id}).one()
        parsed = parse(data, currency=terms.currency)
        existing = conn.execute(EXISTING_BATCH, {"account": account_id, "ref": batch_ref}).first()
        if existing is not None:
            if existing.file_sha256 != parsed.sha256:
                raise errors.SettlementBatchConflictError
            return ImportResult(existing.id, created=False)
        batch_id = uuid4()
        conn.execute(
            insert(SettlementBatch).values(
                id=batch_id,
                account_id=account_id,
                currency=terms.currency,
                batch_ref=batch_ref,
                value_date=value_date,
                file_sha256=parsed.sha256,
                line_count=len(parsed.lines),
                net_minor=parsed.net_minor,
                actor=actor,
            )
        )
        if parsed.lines:
            conn.execute(
                insert(SettlementLine),
                [
                    {
                        "batch_id": batch_id,
                        "line_number": line.line_number,
                        "bank_ref": line.bank_ref,
                        "our_reference": line.our_reference,
                        "direction": line.direction,
                        "amount_minor": line.amount_minor,
                    }
                    for line in parsed.lines
                ],
            )
    return ImportResult(batch_id, created=True)


# --- reconciliation ------------------------------------------------------------------
# Every statement takes only :batch. The fragments below are constants of this module.

BATCH = text(
    "SELECT b.account_id, b.currency, b.value_date, t.fee_account_id, t.fee_tolerance_minor "
    "FROM settlement_batch b JOIN settlement_terms t ON t.account_id = b.account_id "
    "WHERE b.id = :batch"
)
ALREADY_RUN = text("SELECT EXISTS (SELECT 1 FROM reconciliation_run WHERE batch_id = :batch)")
# A payment accepted on or before the value date may still be posted and then belong in
# this file: wait for it rather than call its line missing.
NOT_READY = text(
    "SELECT EXISTS (SELECT 1 FROM settlement_batch b JOIN payment_transaction p "
    "  ON b.account_id IN (p.debit_account_id, p.credit_account_id) "
    "WHERE b.id = :batch AND p.state = 'ACCEPTED' "
    "  AND (p.created_at AT TIME ZONE 'Asia/Kolkata')::date <= b.value_date)"
)

_THIS_BATCH = (
    "this_batch AS ("
    " SELECT b.id, b.account_id, b.value_date, t.settle_within_days"
    " FROM settlement_batch b JOIN settlement_terms t ON t.account_id = b.account_id"
    " WHERE b.id = :batch)"
)
# Payments on the batch's account still waiting, with their original entry unreversed.
# A payment's date is its posting date in India, the calendar of value dates.
_CANDIDATE = (
    "candidate AS ("
    " SELECT p.id, p.amount_minor,"
    "  (CASE WHEN p.debit_account_id = tb.account_id THEN 'IN' ELSE 'OUT' END)"
    "   ::settlement_direction AS direction,"
    "  (e.posted_at AT TIME ZONE 'Asia/Kolkata')::date AS paid_on"
    " FROM this_batch tb"
    " JOIN payment_transaction p ON tb.account_id IN (p.debit_account_id, p.credit_account_id)"
    " JOIN journal_entry e ON e.transaction_id = p.id AND e.reverses_entry_id IS NULL"
    " WHERE p.state = 'AWAITING_SETTLEMENT'"
    "  AND NOT EXISTS (SELECT 1 FROM journal_entry r WHERE r.reverses_entry_id = e.id)"
    "  AND NOT EXISTS (SELECT 1 FROM settlement_match m WHERE m.payment_id = p.id))"
)
# Lines of the batch that have no outcome yet.
_OPEN_LINE = (
    "open_line AS ("
    " SELECT l.id, l.line_number, l.direction, l.amount_minor,"
    "  CASE WHEN l.our_reference ~"
    "   '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'"
    "  THEN l.our_reference::uuid END AS payment_ref"
    " FROM settlement_line l WHERE l.batch_id = :batch"
    "  AND NOT EXISTS (SELECT 1 FROM settlement_match m WHERE m.settlement_line_id = l.id)"
    "  AND NOT EXISTS (SELECT 1 FROM reconciliation_exception x"
    "   WHERE x.settlement_line_id = l.id AND x.kind IN"
    "   ('MISSING_INTERNALLY', 'AMBIGUOUS_MATCH', 'AMOUNT_MISMATCH', 'DUPLICATE_SETTLEMENT')))"
)
_WITH = f"WITH {_THIS_BATCH}, {_CANDIDATE}, {_OPEN_LINE} "

# 1. Our reference names a candidate, and the amount and direction agree.
EXACT = text(
    _WITH + "INSERT INTO settlement_match (settlement_line_id, payment_id, method) "  # noqa: S608
    "SELECT DISTINCT ON (c.id) l.id, c.id, 'EXACT' FROM open_line l JOIN candidate c "
    " ON c.id = l.payment_ref AND c.direction = l.direction AND c.amount_minor = l.amount_minor "
    "ORDER BY c.id, l.line_number"
)
# 2. Our reference names a candidate and only the amount differs. Python decides.
REFERENCED = text(
    _WITH + "SELECT DISTINCT ON (c.id) l.id AS line_id, c.id AS payment_id, l.direction, "
    " c.amount_minor AS expected_minor, l.amount_minor AS received_minor "
    "FROM open_line l JOIN candidate c ON c.id = l.payment_ref AND c.direction = l.direction "
    "ORDER BY c.id, l.line_number"
)
MATCH_WITH_FEE = text(
    "INSERT INTO settlement_match (settlement_line_id, payment_id, method, fee_minor, "
    "fee_entry_id) VALUES (:line, :payment, 'FEE', :fee, :entry)"
)
MISMATCH = text(
    "INSERT INTO reconciliation_exception (kind, batch_id, settlement_line_id, payment_id, "
    "evidence) VALUES ('AMOUNT_MISMATCH', :batch, :line, :payment, jsonb_build_object("
    "'expected_minor', CAST(:expected AS bigint), 'received_minor', CAST(:received AS bigint), "
    "'fee_tolerance_minor', CAST(:tolerance AS bigint)))"
)
SETTLE_MATCHED = text(
    "UPDATE payment_transaction SET state = 'SETTLED' "
    "WHERE state = 'AWAITING_SETTLEMENT' AND id IN (SELECT m.payment_id FROM settlement_match m "
    " JOIN settlement_line l ON l.id = m.settlement_line_id WHERE l.batch_id = :batch)"
)
MARK_MISMATCHED = text(
    "UPDATE payment_transaction SET state = 'MISMATCHED' "
    "WHERE state = 'AWAITING_SETTLEMENT' AND id IN (SELECT payment_id "
    " FROM reconciliation_exception WHERE batch_id = :batch AND kind = 'AMOUNT_MISMATCH')"
)
# 3. Our reference names a payment of this account that is settled or mismatched.
DUPLICATES = text(
    _WITH + "INSERT INTO reconciliation_exception "
    "(kind, batch_id, settlement_line_id, payment_id, evidence) "
    "SELECT 'DUPLICATE_SETTLEMENT', :batch, l.id, p.id, jsonb_build_object('state', p.state) "
    "FROM open_line l JOIN payment_transaction p ON p.id = l.payment_ref "
    "JOIN this_batch tb ON tb.account_id IN (p.debit_account_id, p.credit_account_id) "
    "WHERE p.state IN ('SETTLED', 'MISMATCHED')"
)
# 4. Any other line, by amount and direction, posted within a day of the value date.
_PAIR = (
    ", pair AS (SELECT l.id AS line_id, c.id AS payment_id"
    " FROM open_line l JOIN candidate c ON c.direction = l.direction"
    "  AND c.amount_minor = l.amount_minor"
    " JOIN this_batch tb ON abs(c.paid_on - tb.value_date) <= 1) "
)
UNREFERENCED = text(
    _WITH + _PAIR + "INSERT INTO settlement_match (settlement_line_id, payment_id, method) "  # noqa: S608
    "SELECT line_id, payment_id, 'UNREFERENCED' FROM ("
    " SELECT line_id, payment_id, count(*) OVER (PARTITION BY line_id) AS per_line,"
    "  count(*) OVER (PARTITION BY payment_id) AS per_payment FROM pair) counted "
    "WHERE per_line = 1 AND per_payment = 1"
)
AMBIGUOUS = text(
    _WITH + _PAIR + "INSERT INTO reconciliation_exception "
    "(kind, batch_id, settlement_line_id, evidence) "
    "SELECT 'AMBIGUOUS_MATCH', :batch, line_id, "
    " jsonb_build_object('candidates', jsonb_agg(payment_id ORDER BY payment_id::text)) "
    "FROM pair GROUP BY line_id"
)
MISSING_INTERNALLY = text(
    _WITH + "INSERT INTO reconciliation_exception "  # noqa: S608
    "(kind, batch_id, settlement_line_id, evidence) "
    "SELECT 'MISSING_INTERNALLY', :batch, l.id, '{}'::jsonb FROM open_line l"
)
# 5. A match more than the window after its payment's date.
LATE = text(
    f"WITH {_THIS_BATCH} INSERT INTO reconciliation_exception "  # noqa: S608
    "(kind, batch_id, settlement_line_id, payment_id, evidence) "
    "SELECT 'LATE_SETTLEMENT', :batch, l.id, m.payment_id, jsonb_build_object("
    " 'paid_on', paid.on_date, 'value_date', tb.value_date,"
    " 'settle_within_days', tb.settle_within_days) "
    "FROM this_batch tb JOIN settlement_line l ON l.batch_id = tb.id "
    "JOIN settlement_match m ON m.settlement_line_id = l.id "
    "JOIN journal_entry e ON e.transaction_id = m.payment_id AND e.reverses_entry_id IS NULL "
    "CROSS JOIN LATERAL (SELECT (e.posted_at AT TIME ZONE 'Asia/Kolkata')::date AS on_date) paid "
    "WHERE tb.value_date - paid.on_date > tb.settle_within_days"
)
# 6. A payment still waiting more than the window after its date, raised once.
MISSING_IN_SETTLEMENT = text(
    f"WITH {_THIS_BATCH}, {_CANDIDATE} INSERT INTO reconciliation_exception "  # noqa: S608
    "(kind, batch_id, payment_id, evidence) "
    "SELECT 'MISSING_IN_SETTLEMENT', :batch, c.id, jsonb_build_object("
    " 'paid_on', c.paid_on, 'value_date', tb.value_date,"
    " 'settle_within_days', tb.settle_within_days) "
    "FROM candidate c CROSS JOIN this_batch tb "
    "WHERE tb.value_date - c.paid_on > tb.settle_within_days AND NOT EXISTS ("
    " SELECT 1 FROM reconciliation_exception x "
    " WHERE x.payment_id = c.id AND x.kind = 'MISSING_IN_SETTLEMENT')"
)
FINISH = text("INSERT INTO reconciliation_run (batch_id) VALUES (:batch)")


def reconcile(conn: Connection, batch_id: UUID) -> None:
    """Give every line of the batch an outcome, in the caller's transaction. A batch
    already reconciled is left alone, so a redelivered event changes nothing."""
    set_actor(conn, SYSTEM_CLIENT)  # before the first write, which is audited
    batch = conn.execute(BATCH, {"batch": batch_id}).one()
    conn.execute(LOCK, {"account": batch.account_id})
    # After the lock: a run that held it has committed, and this statement sees it.
    if conn.execute(ALREADY_RUN, {"batch": batch_id}).scalar_one():
        log.info("batch %s is already reconciled", batch_id)
        return
    if conn.execute(NOT_READY, {"batch": batch_id}).scalar_one():
        raise errors.SettlementNotReadyError

    params = {"batch": batch_id}
    conn.execute(EXACT, params)
    for line in conn.execute(REFERENCED, params).all():
        _settle_with_fee_or_mismatch(conn, batch_id, batch, line)
    conn.execute(SETTLE_MATCHED, params)
    conn.execute(MARK_MISMATCHED, params)
    conn.execute(DUPLICATES, params)
    conn.execute(UNREFERENCED, params)
    conn.execute(AMBIGUOUS, params)
    conn.execute(MISSING_INTERNALLY, params)
    conn.execute(SETTLE_MATCHED, params)
    conn.execute(LATE, params)
    conn.execute(MISSING_IN_SETTLEMENT, params)
    conn.execute(FINISH, params)


def _settle_with_fee_or_mismatch(
    conn: Connection, batch_id: UUID, batch: Row[Any], line: Row[Any]
) -> None:
    """`batch` is a BATCH row and `line` a REFERENCED row."""
    # The fee is what the difference costs us: we received less, or the bank took more.
    if line.direction == "IN":
        fee = line.expected_minor - line.received_minor
    else:
        fee = line.received_minor - line.expected_minor
    if not 0 < fee <= batch.fee_tolerance_minor:
        conn.execute(
            MISMATCH,
            {
                "batch": batch_id,
                "line": line.line_id,
                "payment": line.payment_id,
                "expected": line.expected_minor,
                "received": line.received_minor,
                "tolerance": batch.fee_tolerance_minor,
            },
        )
        return
    money = Money(fee, batch.currency)
    entry = post_entry_in(
        conn,
        client_id=SYSTEM_CLIENT,
        idempotency_key=f"fee:{line.line_id}",
        actor=SYSTEM_CLIENT,
        description=f"Bank fee on settlement line {line.line_id}",
        lines=[debit(batch.fee_account_id, money), credit(batch.account_id, money)],
    )
    conn.execute(
        MATCH_WITH_FEE,
        {"line": line.line_id, "payment": line.payment_id, "fee": fee, "entry": entry.entry_id},
    )


RECONCILIATION = Subscription(topic=Topic.SETTLEMENT_RECEIVED, handle=reconcile)
