"""SQL helpers for settlement tests. Like `ledger_sql`, they bypass the services on
purpose, to show that the database itself enforces the settlement rules (ADR-0008)."""

import csv
import hashlib
import io
import json
from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import UUID, uuid4

from ledger_sql import Payment, insert_payment, open_account, post, set_state
from sqlalchemy import Connection, text

VALUE_DATE = date(2026, 12, 10)


@dataclass(frozen=True)
class Bank:
    """An external account with settlement terms, its fee account, and its differences
    account if it has one (ADR-0009)."""

    account: UUID
    fee_account: UUID
    difference_account: UUID | None = None


@dataclass(frozen=True)
class Row:
    """One line of a settlement file."""

    bank_ref: str
    direction: str
    amount_minor: int
    our_reference: str | None = None


def open_bank(
    conn: Connection, *, tolerance: int = 500, window: int = 3, differences: bool = False
) -> Bank:
    """Needs the admin role: only it writes settlement terms. A differences account needs
    revision 0013."""
    account = open_account(conn, account_type="ASSET", allow_negative=True, settles_externally=True)
    fee_account = open_account(conn, account_type="EXPENSE", allow_negative=True)
    conn.execute(
        text(
            "INSERT INTO settlement_terms (account_id, currency, fee_account_id, "
            "fee_tolerance_minor, settle_within_days) "
            "VALUES (:account, 'INR', :fee_account, :tolerance, :window)"
        ),
        {"account": account, "fee_account": fee_account, "tolerance": tolerance, "window": window},
    )
    if not differences:
        return Bank(account, fee_account)
    difference_account = open_account(conn, account_type="EXPENSE", allow_negative=True)
    conn.execute(
        text(
            "UPDATE settlement_terms SET difference_account_id = :differences "
            "WHERE account_id = :account"
        ),
        {"account": account, "differences": difference_account},
    )
    return Bank(account, fee_account, difference_account)


def bank_payment(conn: Connection, bank: Bank, direction: str = "IN", amount: int = 100) -> Payment:
    """An ACCEPTED payment into the bank (IN) or out of it (OUT), and a customer wallet."""
    wallet = open_account(conn, allow_negative=True)
    debit_account, credit_account = (
        (bank.account, wallet) if direction == "IN" else (wallet, bank.account)
    )
    payment_id = insert_payment(
        conn,
        debit_account_id=debit_account,
        credit_account_id=credit_account,
        amount_minor=amount,
        kind="PAYMENT" if direction == "IN" else "PAYOUT",
        counterparty_ref=None if direction == "IN" else "cp-1",
    )
    return Payment(payment_id, debit_account, credit_account, amount)


def awaiting(conn: Connection, bank: Bank, direction: str = "IN", amount: int = 100) -> Payment:
    """A posted bank payment, waiting for its settlement."""
    payment = bank_payment(conn, bank, direction, amount)
    post(conn, payment.lines, payment=payment.id)
    set_state(conn, payment.id, "AWAITING_SETTLEMENT")
    return payment


def insert_batch(
    conn: Connection,
    bank: Bank,
    rows: list[Row],
    *,
    value_date: date = VALUE_DATE,
    batch_ref: str | None = None,
    line_count: int | None = None,
    net_minor: int | None = None,
) -> tuple[UUID, list[int]]:
    """A batch and its lines. The count and net total are right unless given."""
    batch_id = uuid4()
    net = sum(r.amount_minor if r.direction == "IN" else -r.amount_minor for r in rows)
    conn.execute(
        text(
            "INSERT INTO settlement_batch (id, account_id, currency, batch_ref, value_date, "
            "file_sha256, line_count, net_minor, actor) VALUES (:id, :account, 'INR', :ref, "
            ":value_date, :sha, :count, :net, 'tests')"
        ),
        {
            "id": batch_id,
            "account": bank.account,
            "ref": batch_ref or f"batch-{batch_id}",
            "value_date": value_date,
            "sha": hashlib.sha256(batch_id.bytes).hexdigest(),
            "count": len(rows) if line_count is None else line_count,
            "net": net if net_minor is None else net_minor,
        },
    )
    return batch_id, [add_line(conn, batch_id, n, row) for n, row in enumerate(rows, start=1)]


def add_line(conn: Connection, batch_id: UUID, line_number: int, row: Row) -> int:
    line_id: int = conn.execute(
        text(
            "INSERT INTO settlement_line (batch_id, line_number, bank_ref, our_reference, "
            "direction, amount_minor) VALUES (:batch, :n, :ref, :ours, :direction, :amount) "
            "RETURNING id"
        ),
        {
            "batch": batch_id,
            "n": line_number,
            "ref": row.bank_ref,
            "ours": row.our_reference,
            "direction": row.direction,
            "amount": row.amount_minor,
        },
    ).scalar_one()
    return line_id


def row_for(payment: Payment, direction: str = "IN", amount: int | None = None) -> Row:
    """The line a bank would send for the payment, naming it."""
    return Row(
        f"bank-{uuid4()}",
        direction,
        payment.amount_minor if amount is None else amount,
        str(payment.id),
    )


def insert_match(
    conn: Connection,
    line_id: int,
    payment_id: UUID,
    *,
    method: str = "EXACT",
    fee: int = 0,
    fee_entry: UUID | None = None,
) -> None:
    conn.execute(
        text(
            "INSERT INTO settlement_match (settlement_line_id, payment_id, method, fee_minor, "
            "fee_entry_id) VALUES (:line, :payment, :method, :fee, :entry)"
        ),
        {"line": line_id, "payment": payment_id, "method": method, "fee": fee, "entry": fee_entry},
    )


def insert_exception(
    conn: Connection,
    kind: str,
    batch_id: UUID,
    *,
    line_id: int | None = None,
    payment_id: UUID | None = None,
    evidence: dict[str, Any] | None = None,
) -> None:
    conn.execute(
        text(
            "INSERT INTO reconciliation_exception (kind, batch_id, settlement_line_id, "
            "payment_id, evidence) VALUES (:kind, :batch, :line, :payment, :evidence)"
        ),
        {
            "kind": kind,
            "batch": batch_id,
            "line": line_id,
            "payment": payment_id,
            "evidence": json.dumps(evidence or {}),
        },
    )


def finish_run(conn: Connection, batch_id: UUID) -> None:
    conn.execute(text("INSERT INTO reconciliation_run (batch_id) VALUES (:id)"), {"id": batch_id})


def settle_exactly(conn: Connection, bank: Bank, payment: Payment, direction: str = "IN") -> UUID:
    """A batch whose one line settles the payment, matched and finished."""
    batch_id, (line,) = insert_batch(conn, bank, [row_for(payment, direction)])
    insert_match(conn, line, payment.id)
    set_state(conn, payment.id, "SETTLED")
    finish_run(conn, batch_id)
    return batch_id


def settlement_file(rows: list[Row], currency: str = "INR") -> bytes:
    """The file a bank would send for these rows."""
    out = io.StringIO(newline="")
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["bank_ref", "our_reference", "type", "amount", "currency"])
    for row in rows:
        amount = f"{row.amount_minor // 100}.{row.amount_minor % 100:02d}"
        kind = "CR" if row.direction == "IN" else "DR"
        writer.writerow([row.bank_ref, row.our_reference or "", kind, amount, currency])
    return out.getvalue().encode()


def india_today(conn: Connection) -> date:
    """Today in India, the calendar of value dates (ADR-0008), by the database's clock."""
    today: date = conn.execute(
        text("SELECT (now() AT TIME ZONE 'Asia/Kolkata')::date")
    ).scalar_one()
    return today
