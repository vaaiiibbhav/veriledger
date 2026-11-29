"""What gets through when an M2 protection is removed. Each test drops one inside a
rolled-back admin transaction and then does the thing it exists to prevent.

Others live beside the rule they guard: the agreement, transition and unique-entry
rules in test_payment_rules.py, the outbox in test_outbox.py, and the audit log's own
protection in test_audit_log.py.
"""

from uuid import UUID, uuid4

import pytest
from ledger_sql import (
    Payment,
    constraint_of,
    credit,
    debit,
    insert_payment,
    new_payment,
    open_account,
    post,
    run_checks_now,
)
from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import IntegrityError

LOGGED = text("SELECT count(*) FROM audit_log WHERE table_name = :table_name AND row_id = :row_id")


def logged(conn: Connection, table: str, row_id: object) -> int:
    count: int = conn.execute(LOGGED, {"table_name": table, "row_id": str(row_id)}).scalar_one()
    return count


def new_row(conn: Connection, table: str) -> object:
    if table == "payment_transaction":
        return new_payment(conn).id
    if table == "journal_entry":
        a, b = open_account(conn, allow_negative=True), open_account(conn, allow_negative=True)
        return post(conn, [debit(a, 1), credit(b, 1)])
    key_id = uuid4().hex[:16]
    conn.execute(
        text(
            "INSERT INTO api_key (id, client_id, secret_hash, scopes) "
            "VALUES (:id, 'tests', repeat('a', 64), ARRAY['read'])"
        ),
        {"id": key_id},
    )
    return key_id


@pytest.mark.parametrize("table", ["journal_entry", "payment_transaction", "api_key"])
def test_each_audit_trigger_is_what_writes_the_row(admin_conn: Connection, table: str) -> None:
    """The account trigger is shown in test_audit_log.py."""
    with_trigger = new_row(admin_conn, table)
    run_checks_now(admin_conn)
    admin_conn.execute(text("SET CONSTRAINTS ALL DEFERRED"))
    assert logged(admin_conn, table, with_trigger) == 1
    admin_conn.execute(text(f"DROP TRIGGER {table}_audit ON {table}"))
    without_trigger = new_row(admin_conn, table)
    assert logged(admin_conn, table, without_trigger) == 0


@pytest.fixture
def accepted(app_engine: Engine) -> Payment:
    with app_engine.begin() as conn:
        return new_payment(conn)


def test_without_the_trigger_a_payment_can_be_deleted(admin_conn: Connection) -> None:
    payment = insert_payment(admin_conn)  # uncommitted, so nothing else refers to it
    run_checks_now(admin_conn)
    admin_conn.execute(text("DROP TRIGGER payment_transaction_immutable ON payment_transaction"))
    admin_conn.execute(text("DELETE FROM payment_transaction WHERE id = :id"), {"id": payment})


def test_the_truncate_guard_on_payments_works_by_itself(admin_conn: Connection) -> None:
    """CASCADE also reaches the journal and the registry, whose own guards would hide
    whether this one does anything. So they go first."""
    for table in ("journal_entry", "journal_line", "idempotency_key"):
        admin_conn.execute(text(f"DROP TRIGGER {table}_no_truncate ON {table}"))
    truncate = text("TRUNCATE payment_transaction CASCADE")
    with pytest.raises(IntegrityError) as caught, admin_conn.begin_nested():
        admin_conn.execute(truncate)
    assert constraint_of(caught.value) == "ledger_immutable"
    admin_conn.execute(text("DROP TRIGGER payment_transaction_no_truncate ON payment_transaction"))
    admin_conn.execute(truncate)


def test_without_the_unique_constraint_an_external_ref_is_accepted_twice(
    admin_conn: Connection,
) -> None:
    admin_conn.execute(
        text("ALTER TABLE payment_transaction DROP CONSTRAINT uq_payment_transaction_client_id")
    )
    ref = f"ref-{uuid4()}"
    insert_payment(admin_conn, external_ref=ref)
    insert_payment(admin_conn, external_ref=ref)


def test_without_the_check_a_claim_can_name_two_results(
    admin_conn: Connection, accepted: Payment
) -> None:
    admin_conn.execute(
        text("ALTER TABLE idempotency_key DROP CONSTRAINT ck_idempotency_key_one_result")
    )
    a, b = (
        open_account(admin_conn, allow_negative=True),
        open_account(admin_conn, allow_negative=True),
    )
    entry: UUID = post(admin_conn, [debit(a, 1), credit(b, 1)])
    admin_conn.execute(
        text(
            "INSERT INTO idempotency_key "
            "(client_id, key, request_fingerprint, entry_id, payment_id) "
            "VALUES ('tests', :key, repeat('a', 64), :entry, :payment)"
        ),
        {"key": str(uuid4()), "entry": entry, "payment": accepted.id},
    )


@pytest.mark.parametrize(
    ("constraint", "table", "statement"),
    [
        (
            "ck_api_key_client_id_valid",
            "api_key",
            "INSERT INTO api_key (id, client_id, secret_hash, scopes) VALUES "
            "('fedcba9876543210', 'system:posting', repeat('a', 64), ARRAY['read'])",
        ),
        (
            "ck_outbox_events_closed_once",
            "outbox_events",
            "UPDATE outbox_events SET processed_at = now(), dead_lettered_at = now()",
        ),
    ],
)
def test_without_the_check_the_forbidden_row_is_stored(
    admin_conn: Connection, accepted: Payment, constraint: str, table: str, statement: str
) -> None:
    admin_conn.execute(text(f"ALTER TABLE {table} DROP CONSTRAINT {constraint}"))
    admin_conn.execute(text(statement))
