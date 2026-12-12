"""The operator CLI: keys through the admin role, accounts through the app role."""

import hashlib
import json
import subprocess
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from ledger_sql import wait_for
from sqlalchemy import URL, Engine, text

from veriledger import ops
from veriledger.api.auth import authenticate
from veriledger.risk.models import RuleCode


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


VELOCITY = "SELECT params FROM risk_rule_config WHERE rule_code = 'VELOCITY_SPIKE'"


def velocity_params(app_engine: Engine) -> dict[str, float]:
    with app_engine.connect() as conn:
        params: dict[str, float] = conn.execute(text(VELOCITY)).scalar_one()
    return params


@pytest.fixture
def starting_thresholds(app_engine: Engine, admin_engine: Engine) -> Iterator[dict[str, float]]:
    """The thresholds are shared by every test, so a test that changes them puts them back."""
    before = velocity_params(app_engine)
    yield before
    with admin_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE risk_rule_config SET params = CAST(:params AS jsonb) "
                "WHERE rule_code = 'VELOCITY_SPIKE'"
            ),
            {"params": json.dumps(before)},
        )


def set_velocity(*assignments: str) -> int:
    command = ["set-threshold", "--rule", "VELOCITY_SPIKE"]
    for assignment in assignments:
        command += ["--set", assignment]
    return ops.main(command)


def test_the_cli_changes_some_thresholds_and_keeps_the_rest(
    cli: None,
    app_engine: Engine,
    starting_thresholds: dict[str, float],
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert set_velocity("min_count=8", "multiplier=2.5") == 0
    expected = starting_thresholds | {"min_count": 8, "multiplier": 2.5}
    assert velocity_params(app_engine) == expected
    assert json.loads(capsys.readouterr().out) == expected
    with app_engine.connect() as conn:
        logged = conn.execute(
            text(
                "SELECT db_role, actor, before, after FROM audit_log "
                "WHERE table_name = 'risk_rule_config' ORDER BY id DESC LIMIT 1"
            )
        ).one()
    assert (logged.db_role, logged.actor) == ("veriledger_admin", "ops-cli")
    assert (logged.before["params"], logged.after["params"]) == (starting_thresholds, expected)


@pytest.mark.parametrize(
    "assignments",
    [
        ["min_count=0"],
        ["min_count=4.5"],
        ["min_count=true"],
        ["multiplier=NaN"],
        ["history_seconds=60"],  # shorter than the window
        ["made_up=1"],
        ["min_count=6", "multiplier=-1"],  # one good change does not slip through
    ],
)
def test_the_cli_refuses_a_bad_threshold_and_writes_nothing(
    cli: None,
    app_engine: Engine,
    starting_thresholds: dict[str, float],
    capsys: pytest.CaptureFixture[str],
    assignments: list[str],
) -> None:
    assert set_velocity(*assignments) == 1
    assert "VELOCITY_SPIKE" in capsys.readouterr().err
    assert velocity_params(app_engine) == starting_thresholds


@pytest.mark.parametrize(
    "command",
    [
        ["set-threshold", "--rule", "VELOCITY_SPIKE", "--set", "min_count"],
        ["set-threshold", "--rule", "VELOCITY_SPIKE", "--set", "min_count=lots"],
        ["set-threshold", "--rule", "MADE_UP", "--set", "min_count=6"],
        ["set-threshold", "--rule", "VELOCITY_SPIKE"],
    ],
)
def test_the_cli_refuses_a_malformed_command(cli: None, command: list[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        ops.main(command)
    assert caught.value.code == 2


WAITING_ON_A_TRANSACTION = text(
    "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'transactionid' AND NOT granted)"
)


def test_two_threshold_changes_at_once_keep_both(
    app_engine: Engine, admin_engine: Engine, starting_thresholds: dict[str, float]
) -> None:
    """The command locks the row before it reads it. Reading first, it would merge its
    change into thresholds that another change was about to replace, and undo that."""

    def it_waits() -> bool:
        with app_engine.connect() as conn:
            return bool(conn.execute(WAITING_ON_A_TRANSACTION).scalar())

    with ThreadPoolExecutor(max_workers=1) as pool, admin_engine.connect() as other:
        other.execute(
            text(
                "UPDATE risk_rule_config SET params = params || '{\"multiplier\": 2.5}' "
                "WHERE rule_code = 'VELOCITY_SPIKE'"
            )
        )
        change = pool.submit(
            ops.set_thresholds, admin_engine, RuleCode.VELOCITY_SPIKE, {"min_count": 8}
        )
        assert wait_for(it_waits)
        other.commit()
        change.result(timeout=20)
    assert velocity_params(app_engine) == starting_thresholds | {"multiplier": 2.5, "min_count": 8}


def test_changing_a_threshold_needs_the_admin_login(
    cli: None,
    app_engine: Engine,
    starting_thresholds: dict[str, float],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("VERILEDGER_MIGRATIONS_DATABASE_URL")
    assert set_velocity("min_count=8") == 1
    assert "VERILEDGER_MIGRATIONS_DATABASE_URL" in capsys.readouterr().err
    assert velocity_params(app_engine) == starting_thresholds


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
        "import sys, veriledger.app, veriledger.events.__main__, veriledger.risk.__main__, "
        "veriledger.reconciliation.__main__; "
        "print('veriledger.ops' in sys.modules)"
    )
    finished = subprocess.run(  # noqa: S603  (this interpreter, a literal program)
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=True
    )
    assert finished.stdout.strip() == "False"
