"""The API, the relay and the posting worker as three real processes."""

import http.client
import os
import socket
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import httpx2
import pytest
from api_helpers import bearer, payload
from ledger_sql import funded_wallet, open_account, wait_for
from redis import Redis
from sqlalchemy import URL, Engine


def free_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port: int = listener.getsockname()[1]
    return port


@pytest.fixture
def stack(delivery: Redis, app_test_url: URL, redis_test_url: str, tmp_path: Path) -> Iterator[int]:
    """Yields the API's port. The processes' output is printed if the test fails."""
    port = free_port()
    env = os.environ | {
        "VERILEDGER_DATABASE_URL": app_test_url.render_as_string(hide_password=False),
        "VERILEDGER_REDIS_URL": redis_test_url,
    }
    env.pop("VERILEDGER_MIGRATIONS_DATABASE_URL", None)  # the running system gets no admin login
    commands = {
        "api": [
            "-m",
            "uvicorn",
            "veriledger.app:create_app",
            "--factory",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        "relay": ["-m", "veriledger.events", "relay"],
        "posting": ["-m", "veriledger.events", "posting"],
        "risk": ["-m", "veriledger.risk"],
    }
    processes = []
    try:
        for name, command in commands.items():
            with (tmp_path / f"{name}.log").open("wb") as log:
                processes.append(
                    subprocess.Popen(  # noqa: S603  (this interpreter, literal arguments)
                        [sys.executable, *command], env=env, stdout=log, stderr=log
                    )
                )
        yield port
    finally:
        for process in processes:
            process.terminate()
        for process in processes:
            process.wait(timeout=20)
        for log_file in tmp_path.glob("*.log"):
            sys.stdout.write(f"--- {log_file.name}\n{log_file.read_text(errors='replace')}")


def healthy(url: str) -> bool:
    try:
        return httpx2.get(f"{url}/health", timeout=2).status_code == 200
    except httpx2.TransportError:
        return False


def test_a_payment_goes_from_the_api_to_the_ledger(
    stack: int, app_engine: Engine, admin_engine: Engine
) -> None:
    url = f"http://127.0.0.1:{stack}"
    with app_engine.begin() as conn:
        wallet, _ = funded_wallet(conn, 100)
        sink = open_account(conn)
    key = bearer(admin_engine)
    assert wait_for(lambda: healthy(url), seconds=30)

    with httpx2.Client(base_url=url, headers=key, timeout=10) as client:
        accepted = client.post(
            "/v1/transactions",
            json=payload((wallet, sink)),
            headers={"Idempotency-Key": str(uuid4())},
        )
        assert accepted.status_code == 202, accepted.text
        location = accepted.headers["location"]

        def settled() -> bool:
            return bool(client.get(location).json()["state"] == "AWAITING_SETTLEMENT")

        assert wait_for(settled, seconds=30)
        balances = [
            client.get(f"/v1/accounts/{a}/balance").json()["balance_minor"] for a in (wallet, sink)
        ]
    assert balances == [60, 40]


def test_a_repeated_payout_is_posted_and_then_shows_up_as_a_signal(
    stack: int, app_engine: Engine, admin_engine: Engine
) -> None:
    url = f"http://127.0.0.1:{stack}"
    with app_engine.begin() as conn:
        wallet, _ = funded_wallet(conn, 100)
        sink = open_account(conn)
    key = bearer(admin_engine)
    assert wait_for(lambda: healthy(url), seconds=30)

    with httpx2.Client(base_url=url, headers=key, timeout=10) as client:
        payments = []
        for _ in range(2):
            accepted = client.post(
                "/v1/transactions",
                json=payload((wallet, sink), kind="PAYOUT", counterparty_ref="cp-1"),
                headers={"Idempotency-Key": str(uuid4())},
            )
            assert accepted.status_code == 202, accepted.text
            payments.append(accepted.json()["id"])

        def signals() -> list[dict[str, str]]:
            return [
                signal
                for payment in payments
                for signal in client.get("/v1/risk/signals", params={"payment_id": payment}).json()[
                    "signals"
                ]
            ]

        assert wait_for(lambda: bool(signals()), seconds=30)
        [signal] = signals()
        states = [client.get(f"/v1/transactions/{p}").json()["state"] for p in payments]
    assert signal["rule_code"] == "DUPLICATE_PAYOUT"
    assert states == ["AWAITING_SETTLEMENT"] * 2


def test_a_chunked_body_over_the_limit_is_refused_by_the_real_server(stack: int) -> None:
    assert wait_for(lambda: healthy(f"http://127.0.0.1:{stack}"), seconds=30)
    connection = http.client.HTTPConnection("127.0.0.1", stack, timeout=10)
    try:
        connection.request(
            "POST",
            "/v1/transactions",
            body=iter([b"x" * 6000] * 3),  # no Content-Length: sent in chunks
            headers={"Content-Type": "application/json"},
            encode_chunked=True,
        )
        response = connection.getresponse()
        assert response.status == 413
        assert b"BODY_TOO_LARGE" in response.read()
    finally:
        connection.close()
