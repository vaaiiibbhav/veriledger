"""The api_key table: only the admin role writes it, and no secret is stored or logged."""

from uuid import uuid4

import psycopg
import pytest
from ledger_sql import constraint_of
from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import IntegrityError, ProgrammingError

INSERT_KEY = text(
    "INSERT INTO api_key (id, client_id, secret_hash, scopes) "
    "VALUES (:id, :client_id, :secret_hash, :scopes)"
)


def key_row(**changes: object) -> dict[str, object]:
    row: dict[str, object] = {
        "id": uuid4().hex[:16],
        "client_id": "tests",
        "secret_hash": "a" * 64,
        "scopes": ["read"],
    }
    return row | changes


@pytest.mark.parametrize(
    ("change", "constraint"),
    [
        ({"id": "not-sixteen-hex"}, "ck_api_key_id_format"),
        ({"client_id": " "}, "ck_api_key_client_id_valid"),
        ({"client_id": "c" * 256}, "ck_api_key_client_id_valid"),
        ({"client_id": "system:posting"}, "ck_api_key_client_id_valid"),
        ({"secret_hash": "the-secret-itself"}, "ck_api_key_secret_hash_format"),
        ({"scopes": []}, "ck_api_key_scopes_valid"),
        ({"scopes": ["read", "admin"]}, "ck_api_key_scopes_valid"),
    ],
)
def test_malformed_keys_are_rejected(
    admin_conn: Connection, change: dict[str, object], constraint: str
) -> None:
    with pytest.raises(IntegrityError) as caught:
        admin_conn.execute(INSERT_KEY, key_row(**change))
    assert constraint_of(caught.value) == constraint


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO api_key (id, client_id, secret_hash, scopes) "
        "VALUES ('0123456789abcdef', 'intruder', repeat('a', 64), ARRAY['read'])",
        "UPDATE api_key SET revoked_at = NULL",
        "DELETE FROM api_key",
    ],
)
def test_the_app_role_can_only_read_keys(app_engine: Engine, statement: str) -> None:
    with app_engine.connect() as conn, pytest.raises(ProgrammingError) as caught:
        conn.execute(text(statement))
    assert isinstance(caught.value.orig, psycopg.errors.InsufficientPrivilege)


def test_key_changes_are_logged_without_the_secret_hash(admin_conn: Connection) -> None:
    row = key_row()
    admin_conn.execute(INSERT_KEY, row)
    admin_conn.execute(
        text("UPDATE api_key SET revoked_at = now() WHERE id = :id"), {"id": row["id"]}
    )
    created, revoked = admin_conn.execute(
        text(
            "SELECT before, after FROM audit_log "
            "WHERE table_name = 'api_key' AND row_id = :id ORDER BY id"
        ),
        {"id": row["id"]},
    ).all()
    assert created.after["client_id"] == "tests"
    assert revoked.after["revoked_at"] is not None
    for logged in (created.after, revoked.before, revoked.after):
        assert "secret_hash" not in logged


APP_TIMEOUTS = {
    "lock_timeout": "5s",
    "statement_timeout": "10s",
    "idle_in_transaction_session_timeout": "15s",
}


def session_setting(engine: Engine, name: str) -> str:
    with engine.connect() as conn:
        value: str = conn.execute(
            text("SELECT current_setting(:name)"), {"name": name}
        ).scalar_one()
    return value


@pytest.mark.parametrize(("setting", "value"), APP_TIMEOUTS.items())
def test_the_app_role_has_session_timeouts(app_engine: Engine, setting: str, value: str) -> None:
    assert session_setting(app_engine, setting) == value


@pytest.mark.parametrize("setting", APP_TIMEOUTS)
def test_migrations_run_without_those_timeouts(admin_engine: Engine, setting: str) -> None:
    assert session_setting(admin_engine, setting) == "0"
