"""The audit log (I8): written by the database, for every writer, and append-only."""

from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from ledger_sql import constraint_of, inr, open_account
from sqlalchemy import Connection, Engine, Row, text
from sqlalchemy.exc import IntegrityError, ProgrammingError

from veriledger.audit import set_actor
from veriledger.ledger import service

HISTORY = text(
    "SELECT db_role, actor, action, before, after FROM audit_log "
    "WHERE table_name = :table_name AND row_id = :row_id ORDER BY id"
)


def history(conn: Connection, table: str, row_id: object) -> list[Row[Any]]:
    return list(conn.execute(HISTORY, {"table_name": table, "row_id": str(row_id)}))


def test_a_new_account_is_logged_with_the_database_login_and_the_claimed_actor(
    app_engine: Engine,
) -> None:
    with app_engine.begin() as conn:
        set_actor(conn, "ops:alice")
        account = open_account(conn)
    with app_engine.connect() as conn:
        [row] = history(conn, "account", account)
    assert (row.db_role, row.actor, row.action) == ("veriledger_app", "ops:alice", "INSERT")
    assert row.before is None
    assert row.after["id"] == str(account)
    assert row.after["allow_negative"] is False


def test_a_posting_is_logged_with_the_entry_actor(app_engine: Engine) -> None:
    with app_engine.begin() as conn:
        a, b = open_account(conn, allow_negative=True), open_account(conn, allow_negative=True)
    posted = service.post_entry(
        app_engine,
        client_id="tests",
        idempotency_key=str(uuid4()),
        actor="tests:poster",
        description="audited",
        lines=[service.debit(a, inr(1)), service.credit(b, inr(1))],
    )
    with app_engine.connect() as conn:
        [row] = history(conn, "journal_entry", posted.entry_id)
    assert (row.actor, row.action) == ("tests:poster", "INSERT")
    assert row.after["actor"] == "tests:poster"


def test_the_claimed_actor_ends_with_its_transaction(app_engine: Engine) -> None:
    """The setting is local, so a pooled connection cannot pass an actor on."""
    with app_engine.connect() as conn:
        with conn.begin():
            set_actor(conn, "first")
            open_account(conn)
        with conn.begin():
            second = open_account(conn)
        [row] = history(conn, "account", second)
    assert row.actor is None


def test_an_admin_change_is_logged_with_before_and_after(admin_conn: Connection) -> None:
    account = open_account(admin_conn)
    admin_conn.execute(
        text("UPDATE account SET allow_negative = true WHERE id = :id"), {"id": account}
    )
    change = history(admin_conn, "account", account)[-1]
    assert (change.db_role, change.action) == ("veriledger_admin", "UPDATE")
    assert (change.before["allow_negative"], change.after["allow_negative"]) == (False, True)


def test_without_the_audit_trigger_a_change_leaves_no_trace(admin_conn: Connection) -> None:
    admin_conn.execute(text("DROP TRIGGER account_audit ON account"))
    account = open_account(admin_conn)
    assert history(admin_conn, "account", account) == []


@pytest.fixture
def logged_account(app_engine: Engine) -> UUID:
    """A committed account, so the log is not empty."""
    with app_engine.begin() as conn:
        return open_account(conn)


FORGE = (
    "INSERT INTO audit_log (db_role, action, table_name, row_id) "
    "VALUES ('veriledger_admin', 'INSERT', 'account', 'forged')"
)
CHANGES = [
    "UPDATE audit_log SET actor = 'someone else'",
    "DELETE FROM audit_log",
    "TRUNCATE audit_log",
]


@pytest.mark.parametrize("statement", [FORGE, *CHANGES])
def test_the_app_role_cannot_write_or_change_the_log(app_engine: Engine, statement: str) -> None:
    with app_engine.connect() as conn, pytest.raises(ProgrammingError) as caught:
        conn.execute(text(statement))
    assert isinstance(caught.value.orig, psycopg.errors.InsufficientPrivilege)


@pytest.mark.parametrize("statement", CHANGES)
def test_even_the_admin_role_cannot_change_the_log(
    admin_conn: Connection, logged_account: UUID, statement: str
) -> None:
    with pytest.raises(IntegrityError) as caught:
        admin_conn.execute(text(statement))
    assert constraint_of(caught.value) == "ledger_immutable"


@pytest.mark.parametrize(
    ("trigger", "statement"),
    [
        ("audit_log_immutable", "DELETE FROM audit_log"),
        ("audit_log_no_truncate", "TRUNCATE audit_log"),
    ],
)
def test_without_the_triggers_the_log_can_be_erased(
    admin_conn: Connection, logged_account: UUID, trigger: str, statement: str
) -> None:
    admin_conn.execute(text(f"DROP TRIGGER {trigger} ON audit_log"))
    admin_conn.execute(text(statement))
