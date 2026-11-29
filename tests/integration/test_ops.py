"""The operator CLI: keys through the admin role, accounts through the app role."""

import hashlib
import subprocess
import sys
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import URL, Engine, text

from veriledger import ops
from veriledger.api.auth import authenticate


@pytest.fixture
def cli(monkeypatch: pytest.MonkeyPatch, app_test_url: URL, admin_test_url: URL) -> None:
    """Point the CLI at the test database."""
    for name, url in (
        ("VERILEDGER_DATABASE_URL", app_test_url),
        ("VERILEDGER_MIGRATIONS_DATABASE_URL", admin_test_url),
    ):
        monkeypatch.setenv(name, url.render_as_string(hide_password=False))


def test_a_created_key_authenticates_and_only_its_hash_is_stored(
    cli: None,
    app_engine: Engine,
    admin_engine: Engine,
    capsys: pytest.CaptureFixture[str],
) -> None:
    client_id = f"cli-{uuid4()}"
    command = ["create-key", "--client-id", client_id, "--scope", "read"]
    assert ops.main(command) == 0
    token = capsys.readouterr().out.strip()
    caller = authenticate(app_engine, token)
    assert caller is not None
    assert (caller.client_id, caller.scopes) == (client_id, frozenset({"read"}))

    secret = token.rsplit("_", 1)[1]
    with admin_engine.connect() as conn:
        stored = conn.execute(
            text("SELECT secret_hash FROM api_key WHERE id = :id"), {"id": caller.key_id}
        ).scalar_one()
        logged = conn.execute(
            text("SELECT db_role, actor, after::text AS row FROM audit_log WHERE row_id = :id"),
            {"id": caller.key_id},
        ).one()
    assert stored == hashlib.sha256(secret.encode()).hexdigest()
    assert (logged.db_role, logged.actor) == ("veriledger_admin", "ops-cli")
    assert secret not in logged.row
    assert stored not in logged.row


def test_a_revoked_key_no_longer_authenticates(
    cli: None, app_engine: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    ops.main(["create-key", "--client-id", "cli", "--scope", "read"])
    token = capsys.readouterr().out.strip()
    key_id = token.split("_")[1]
    assert ops.main(["revoke-key", "--key-id", key_id]) == 0
    assert authenticate(app_engine, token) is None
    with app_engine.connect() as conn:
        logged = conn.execute(
            text(
                "SELECT db_role, actor FROM audit_log "
                "WHERE table_name = 'api_key' AND row_id = :id AND action = 'UPDATE'"
            ),
            {"id": key_id},
        ).one()
    assert tuple(logged) == ("veriledger_admin", "ops-cli")
    assert ops.main(["revoke-key", "--key-id", key_id]) == 1  # nothing left to revoke


@pytest.mark.parametrize("client_id", ["system:posting", " "])
def test_a_reserved_or_blank_client_id_is_refused(
    cli: None, capsys: pytest.CaptureFixture[str], client_id: str
) -> None:
    assert ops.main(["create-key", "--client-id", client_id, "--scope", "read"]) == 1
    assert capsys.readouterr().out == ""


def test_an_account_is_created_with_the_app_role_and_logged(
    cli: None, app_engine: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    code = f"CLI-{uuid4()}"
    command = [
        "create-account",
        "--code",
        code,
        "--name",
        "Cash",
        "--type",
        "ASSET",
        "--currency",
        "INR",
    ]
    assert ops.main(command) == 0
    account = UUID(capsys.readouterr().out.strip())
    with app_engine.connect() as conn:
        logged = conn.execute(
            text("SELECT db_role, actor FROM audit_log WHERE row_id = :id"), {"id": str(account)}
        ).one()
    assert tuple(logged) == ("veriledger_app", "ops-cli")
    assert ops.main(command) == 1
    assert "DUPLICATE_ACCOUNT_CODE" in capsys.readouterr().err


def test_in_the_package_only_the_operator_cli_names_the_admin_login() -> None:
    package = Path(ops.__file__).parent
    naming = [
        source.relative_to(package).as_posix()
        for source in package.rglob("*.py")
        if ops.ADMIN_URL in source.read_text(encoding="utf-8")
    ]
    assert naming == ["ops.py"]


def test_the_api_and_the_workers_never_import_the_operator_cli() -> None:
    code = (
        "import sys, veriledger.app, veriledger.events.__main__, veriledger.risk.__main__; "
        "print('veriledger.ops' in sys.modules)"
    )
    finished = subprocess.run(  # noqa: S603  (this interpreter, a literal program)
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=True
    )
    assert finished.stdout.strip() == "False"
