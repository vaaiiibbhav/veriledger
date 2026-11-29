"""The runtime role must not be able to bypass database-enforced invariants (amendment C6)."""

from collections.abc import Iterator

import psycopg
import pytest
from sqlalchemy import URL, Connection, text
from sqlalchemy.exc import ProgrammingError

from veriledger.db import make_engine


@pytest.fixture
def app_conn(app_test_url: URL) -> Iterator[Connection]:
    engine = make_engine(app_test_url)
    try:
        with engine.connect() as conn:
            yield conn
    finally:
        engine.dispose()


def test_errors_carry_no_bound_values(app_conn: Connection) -> None:
    """Every engine hides parameters, so values stay out of tracebacks and logs."""
    with pytest.raises(ProgrammingError) as caught:
        app_conn.execute(text("SELECT :value FROM no_such_table"), {"value": "MARKER-VALUE"})
    assert "no_such_table" in str(caught.value)
    assert "MARKER-VALUE" not in str(caught.value)


def test_app_role_is_not_a_superuser(app_conn: Connection) -> None:
    is_super = app_conn.execute(
        text("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
    ).scalar_one()
    assert is_super is False


@pytest.mark.parametrize(
    "statement",
    [
        pytest.param("CREATE TABLE app_role_probe (id int)", id="create-schema-objects"),
        pytest.param("SET session_replication_role = replica", id="disable-triggers"),
    ],
)
def test_app_role_is_denied(app_conn: Connection, statement: str) -> None:
    with pytest.raises(ProgrammingError) as exc_info:
        app_conn.execute(text(statement))
    assert isinstance(exc_info.value.orig, psycopg.errors.InsufficientPrivilege)
