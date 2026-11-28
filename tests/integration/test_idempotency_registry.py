from uuid import UUID, uuid4

import psycopg
import pytest
from ledger_sql import constraint_of, credit, debit, open_account, post
from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import IntegrityError, ProgrammingError

CLAIM = text(
    "INSERT INTO idempotency_key (client_id, key, request_fingerprint, entry_id) "
    "VALUES (:client_id, :key, :fingerprint, :entry_id)"
)
FINGERPRINT = "a" * 64


def claim(
    conn: Connection,
    entry_id: UUID,
    *,
    key: str,
    client_id: str = "tests",
    fingerprint: str = FINGERPRINT,
) -> None:
    conn.execute(
        CLAIM,
        {"client_id": client_id, "key": key, "fingerprint": fingerprint, "entry_id": entry_id},
    )


@pytest.fixture
def claimed(app_engine: Engine) -> tuple[str, UUID]:
    """A committed key and the entry it points to."""
    key = str(uuid4())
    with app_engine.begin() as conn:
        a, b = open_account(conn, allow_negative=True), open_account(conn, allow_negative=True)
        entry = post(conn, [debit(a, 1), credit(b, 1)])
        claim(conn, entry, key=key)
    return key, entry


def test_a_key_can_be_claimed_only_once_per_client(
    app_engine: Engine, claimed: tuple[str, UUID]
) -> None:
    key, entry = claimed
    with pytest.raises(IntegrityError) as caught, app_engine.begin() as conn:
        claim(conn, entry, key=key)
    assert constraint_of(caught.value) == "pk_idempotency_key"
    with app_engine.begin() as conn:
        claim(conn, entry, key=key, client_id="another-client")


def test_without_the_primary_key_a_duplicate_is_accepted(
    admin_conn: Connection, claimed: tuple[str, UUID]
) -> None:
    key, entry = claimed
    admin_conn.execute(text("ALTER TABLE idempotency_key DROP CONSTRAINT pk_idempotency_key"))
    claim(admin_conn, entry, key=key)


def test_a_key_cannot_point_at_a_missing_entry(app_engine: Engine) -> None:
    with pytest.raises(IntegrityError) as caught, app_engine.begin() as conn:
        claim(conn, uuid4(), key=str(uuid4()))  # the foreign key is checked at commit
    assert constraint_of(caught.value) == "fk_idempotency_key_entry_id_journal_entry"


@pytest.mark.parametrize(
    ("field", "value", "constraint"),
    [
        ("client_id", " ", "ck_idempotency_key_client_id_valid"),
        ("key", "", "ck_idempotency_key_key_valid"),
        ("key", "k" * 256, "ck_idempotency_key_key_valid"),
        ("fingerprint", "not-a-digest", "ck_idempotency_key_fingerprint_format"),
    ],
)
def test_malformed_claims_are_rejected(
    app_engine: Engine, field: str, value: str, constraint: str
) -> None:
    fields = {"client_id": "tests", "key": str(uuid4()), "fingerprint": FINGERPRINT, field: value}
    with pytest.raises(IntegrityError) as caught, app_engine.begin() as conn:
        claim(conn, uuid4(), **fields)
    assert constraint_of(caught.value) == constraint


MUTATIONS = [
    "UPDATE idempotency_key SET request_fingerprint = repeat('b', 64)",
    "DELETE FROM idempotency_key",
    "TRUNCATE idempotency_key",
]


@pytest.mark.parametrize("statement", MUTATIONS)
def test_app_role_cannot_change_the_registry(app_engine: Engine, statement: str) -> None:
    with app_engine.connect() as conn, pytest.raises(ProgrammingError) as caught:
        conn.execute(text(statement))
    assert isinstance(caught.value.orig, psycopg.errors.InsufficientPrivilege)


@pytest.mark.parametrize("statement", MUTATIONS)
def test_even_the_admin_role_cannot_change_the_registry(
    admin_conn: Connection, claimed: tuple[str, UUID], statement: str
) -> None:
    with pytest.raises(IntegrityError) as caught:
        admin_conn.execute(text(statement))
    assert constraint_of(caught.value) == "ledger_immutable"


@pytest.mark.parametrize(
    ("trigger", "statement"),
    [
        ("idempotency_key_immutable", "DELETE FROM idempotency_key"),
        ("idempotency_key_no_truncate", "TRUNCATE idempotency_key"),
    ],
)
def test_without_the_triggers_the_registry_can_be_erased(
    admin_conn: Connection, claimed: tuple[str, UUID], trigger: str, statement: str
) -> None:
    admin_conn.execute(text(f"DROP TRIGGER {trigger} ON idempotency_key"))
    admin_conn.execute(text(statement))
