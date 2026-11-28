from uuid import uuid4

import pytest
from ledger_sql import constraint_of
from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import IntegrityError

INSERT = text(
    "INSERT INTO account (code, name, type, currency) "
    "VALUES (:code, 'Test account', 'ASSET', :currency) "
    "RETURNING id, allow_negative, created_at"
)


def test_app_role_can_open_an_account_with_safe_defaults(app_engine: Engine) -> None:
    with app_engine.begin() as conn:
        row = conn.execute(INSERT, {"code": f"A-{uuid4()}", "currency": "INR"}).one()
    assert row.id is not None
    assert row.allow_negative is False
    assert row.created_at.tzinfo is not None


@pytest.mark.parametrize(
    ("code", "currency", "constraint"),
    [
        ("ok", "inr", "ck_account_currency_format"),
        ("ok", "IN", "ck_account_currency_format"),
        ("ok", "I1R", "ck_account_currency_format"),
        ("   ", "INR", "ck_account_code_not_blank"),
    ],
)
def test_malformed_accounts_are_rejected(
    admin_conn: Connection, code: str, currency: str, constraint: str
) -> None:
    with pytest.raises(IntegrityError) as caught:
        admin_conn.execute(INSERT, {"code": code, "currency": currency})
    assert constraint_of(caught.value) == constraint


def test_account_codes_are_unique(admin_conn: Connection) -> None:
    admin_conn.execute(INSERT, {"code": "DUP", "currency": "INR"})
    with pytest.raises(IntegrityError) as caught:
        admin_conn.execute(INSERT, {"code": "DUP", "currency": "USD"})
    assert constraint_of(caught.value) == "uq_account_code"


def test_currency_check_is_what_rejects_bad_currencies(admin_conn: Connection) -> None:
    admin_conn.execute(text("ALTER TABLE account DROP CONSTRAINT ck_account_currency_format"))
    admin_conn.execute(INSERT, {"code": f"A-{uuid4()}", "currency": "inr"})


def test_unique_constraint_is_what_rejects_duplicate_codes(admin_conn: Connection) -> None:
    admin_conn.execute(text("ALTER TABLE account DROP CONSTRAINT uq_account_code"))
    admin_conn.execute(INSERT, {"code": "DUP", "currency": "INR"})
    admin_conn.execute(INSERT, {"code": "DUP", "currency": "INR"})


def test_code_check_is_what_rejects_blank_codes(admin_conn: Connection) -> None:
    admin_conn.execute(text("ALTER TABLE account DROP CONSTRAINT ck_account_code_not_blank"))
    admin_conn.execute(INSERT, {"code": "   ", "currency": "INR"})
