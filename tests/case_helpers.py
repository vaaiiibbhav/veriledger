"""Helpers for tests of cases (ADR-0009): settle a file through the real services, and
find the case an exception opened."""

from datetime import date
from uuid import UUID, uuid4

from settlement_sql import Bank, Row, settlement_file
from sqlalchemy import Engine, text

from veriledger.ledger.service import domain_errors
from veriledger.reconciliation.service import import_batch, reconcile


def settle(engine: Engine, bank: Bank, rows: list[Row], value_date: date) -> UUID:
    """Import a file of these rows and reconcile it."""
    batch_id = import_batch(
        engine,
        account_id=bank.account,
        batch_ref=f"batch-{uuid4()}",
        value_date=value_date,
        data=settlement_file(rows),
        actor="ops:tests",
    ).batch_id
    with domain_errors(), engine.begin() as conn:
        reconcile(conn, batch_id)
    return batch_id


def case_of(engine: Engine, batch: UUID, kind: str) -> int:
    """The case of the batch's one exception of this kind."""
    with engine.connect() as conn:
        case_id: int = conn.execute(
            text(
                "SELECT c.id FROM review_case c JOIN reconciliation_exception x "
                "ON x.id = c.exception_id WHERE x.batch_id = :batch AND x.kind = :kind"
            ),
            {"batch": batch, "kind": kind},
        ).scalar_one()
    return case_id
