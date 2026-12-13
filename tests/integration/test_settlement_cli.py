"""Setting up a bank account and importing its files from the command line (ADR-0008).
Terms go through the operator CLI with the admin login; files through the app role."""

import json
from datetime import date
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from settlement_sql import Bank, Row, awaiting, india_today, row_for, settlement_file
from sqlalchemy import URL, Engine, text

from veriledger import ops
from veriledger.ledger.service import domain_errors
from veriledger.reconciliation import __main__ as reconciliation_cli
from veriledger.reconciliation.service import reconcile


@pytest.fixture
def cli(monkeypatch: pytest.MonkeyPatch, app_test_url: URL, admin_test_url: URL) -> None:
    for name, url in (
        ("VERILEDGER_DATABASE_URL", app_test_url),
        ("VERILEDGER_MIGRATIONS_DATABASE_URL", admin_test_url),
    ):
        monkeypatch.setenv(name, url.render_as_string(hide_password=False))


def create_account(capsys: pytest.CaptureFixture[str], kind: str, *flags: str) -> tuple[UUID, str]:
    code = f"CLI-{uuid4()}"
    command = ["create-account", "--code", code, "--name", "Bank"]
    command += ["--type", kind, "--currency", "INR", *flags]
    assert ops.main(command) == 0
    return UUID(capsys.readouterr().out.strip()), code


def set_terms(account: str, fee_account: str, tolerance: int, *more: str) -> int:
    return ops.main(
        [
            "set-settlement-terms",
            "--account",
            account,
            "--fee-account",
            fee_account,
            "--fee-tolerance-minor",
            str(tolerance),
            "--settle-within-days",
            "2",
            *more,
        ]
    )


def test_an_external_account_and_its_terms_are_set_up_from_the_cli(
    cli: None, app_engine: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    account, code = create_account(capsys, "ASSET", "--settles-externally", "--allow-negative")
    fee_account, fee_code = create_account(capsys, "EXPENSE", "--allow-negative")

    assert set_terms(code, fee_code, 300) == 0
    assert json.loads(capsys.readouterr().out)["fee_tolerance_minor"] == 300
    assert set_terms(code, fee_code, 400) == 0  # a change replaces the terms
    capsys.readouterr()

    with app_engine.connect() as conn:
        terms = conn.execute(
            text(
                "SELECT fee_account_id, fee_tolerance_minor, settle_within_days "
                "FROM settlement_terms WHERE account_id = :id"
            ),
            {"id": account},
        ).one()
        logged = conn.execute(
            text(
                "SELECT DISTINCT db_role, actor FROM audit_log "
                "WHERE table_name = 'settlement_terms' AND row_id = :id"
            ),
            {"id": str(account)},
        ).all()
    assert tuple(terms) == (fee_account, 400, 2)
    assert [tuple(row) for row in logged] == [("veriledger_admin", "ops-cli")]


def test_terms_may_name_a_differences_account_and_a_change_can_drop_it(
    cli: None, app_engine: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    account, code = create_account(capsys, "ASSET", "--settles-externally", "--allow-negative")
    _, fee_code = create_account(capsys, "EXPENSE", "--allow-negative")
    differences, differences_code = create_account(capsys, "EXPENSE", "--allow-negative")

    assert set_terms(code, fee_code, 300, "--difference-account", differences_code) == 0
    assert json.loads(capsys.readouterr().out)["difference_account"] == differences_code
    assert difference_account_of(app_engine, account) == differences
    assert set_terms(code, fee_code, 300) == 0  # the terms are replaced as a whole
    assert json.loads(capsys.readouterr().out)["difference_account"] is None
    assert difference_account_of(app_engine, account) is None


def difference_account_of(engine: Engine, account: UUID) -> UUID | None:
    with engine.connect() as conn:
        found: UUID | None = conn.execute(
            text("SELECT difference_account_id FROM settlement_terms WHERE account_id = :id"),
            {"id": account},
        ).scalar_one()
    return found


def test_an_unknown_differences_account_is_refused(
    cli: None, capsys: pytest.CaptureFixture[str]
) -> None:
    _, code = create_account(capsys, "ASSET", "--settles-externally")
    _, fee_code = create_account(capsys, "EXPENSE")
    assert set_terms(code, fee_code, 300, "--difference-account", f"NOPE-{uuid4()}") == 1
    assert "ACCOUNT_NOT_FOUND" in capsys.readouterr().err


def test_a_differences_account_that_may_not_go_negative_is_refused(
    cli: None, capsys: pytest.CaptureFixture[str]
) -> None:
    _, code = create_account(capsys, "ASSET", "--settles-externally")
    _, fee_code = create_account(capsys, "EXPENSE")
    _, differences_code = create_account(capsys, "EXPENSE")
    assert set_terms(code, fee_code, 300, "--difference-account", differences_code) == 1
    assert "settlement_terms_accounts" in capsys.readouterr().err


def test_terms_for_an_internal_account_are_refused(
    cli: None, capsys: pytest.CaptureFixture[str]
) -> None:
    _, code = create_account(capsys, "ASSET")
    _, fee_code = create_account(capsys, "EXPENSE")
    assert set_terms(code, fee_code, 300) == 1
    assert "settlement_terms_accounts" in capsys.readouterr().err


def test_terms_for_an_unknown_account_are_refused(
    cli: None, capsys: pytest.CaptureFixture[str]
) -> None:
    _, fee_code = create_account(capsys, "EXPENSE")
    assert set_terms(f"NOPE-{uuid4()}", fee_code, 300) == 1
    assert "ACCOUNT_NOT_FOUND" in capsys.readouterr().err


def test_setting_terms_needs_the_admin_login(
    cli: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _, code = create_account(capsys, "ASSET", "--settles-externally")
    _, fee_code = create_account(capsys, "EXPENSE")
    monkeypatch.delenv("VERILEDGER_MIGRATIONS_DATABASE_URL")
    assert set_terms(code, fee_code, 300) == 1
    assert "VERILEDGER_MIGRATIONS_DATABASE_URL" in capsys.readouterr().err


def code_of(engine: Engine, bank: Bank) -> str:
    with engine.connect() as conn:
        code: str = conn.execute(
            text("SELECT code FROM account WHERE id = :id"), {"id": bank.account}
        ).scalar_one()
        return code


def import_file(account: str, path: Path, value_date: date, ref: str = "cli") -> int:
    return reconciliation_cli.main(
        [
            "import",
            "--account",
            account,
            "--batch-ref",
            ref,
            "--value-date",
            value_date.isoformat(),
            str(path),
        ]
    )


def test_a_file_is_imported_once_and_its_exceptions_are_reported(
    cli: None,
    app_engine: Engine,
    bank: Bank,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with app_engine.begin() as conn:
        payment = awaiting(conn, bank)
        today = india_today(conn)
    path = tmp_path / "settlement.csv"
    path.write_bytes(settlement_file([row_for(payment), Row("b-2", "OUT", 99)]))

    code = code_of(app_engine, bank)
    assert import_file(code, path, today) == 0
    batch = UUID(capsys.readouterr().out.strip())
    assert import_file(code, path, today) == 0
    assert capsys.readouterr().out.strip() == f"{batch} (already imported)"

    with domain_errors(), app_engine.begin() as conn:
        reconcile(conn, batch)
    assert reconciliation_cli.main(["exceptions", "--batch", str(batch)]) == 0
    [reported] = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert reported == {
        "kind": "MISSING_INTERNALLY",
        "line_number": 2,
        "bank_ref": "b-2",
        "payment_id": None,
        "evidence": {},
    }


def test_a_bad_file_is_refused_without_repeating_its_content(
    cli: None, app_engine: Engine, bank: Bank, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "settlement.csv"
    path.write_text(
        "bank_ref,our_reference,type,amount,currency\nb-1,,CR,SECRET,INR\n", encoding="utf-8"
    )
    assert import_file(code_of(app_engine, bank), path, date(2026, 12, 1)) == 1
    error = capsys.readouterr().err
    assert error.startswith("line 2, amount:")
    assert "SECRET" not in error


def test_an_import_for_an_account_without_terms_is_refused(
    cli: None, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, code = create_account(capsys, "ASSET")
    path = tmp_path / "settlement.csv"
    path.write_bytes(settlement_file([]))
    assert import_file(code, path, date(2026, 12, 1)) == 1
    assert "NO_SETTLEMENT_TERMS" in capsys.readouterr().err


def test_an_import_for_an_unknown_account_is_refused(
    cli: None, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "settlement.csv"
    path.write_bytes(settlement_file([]))
    assert import_file(f"NOPE-{uuid4()}", path, date(2026, 12, 1)) == 1
    assert "ACCOUNT_NOT_FOUND" in capsys.readouterr().err
