import time

from fastapi.testclient import TestClient
from sqlalchemy import make_url

from veriledger.app import create_app
from veriledger.config import Settings

# Port 1 on loopback: nothing listens there, so every connection attempt fails.
UNREACHABLE = Settings(
    database_url=make_url("postgresql+psycopg://nobody:x@127.0.0.1:1/none"),
    redis_url="redis://127.0.0.1:1/0",
)


def test_health_is_ok_without_a_database() -> None:
    with TestClient(create_app(UNREACHABLE)) as client:
        response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_ready_returns_503_quickly_and_leaks_nothing_when_database_is_down() -> None:
    with TestClient(create_app(UNREACHABLE)) as client:
        started = time.monotonic()
        response = client.get("/ready")
        elapsed = time.monotonic() - started
    assert response.status_code == 503
    assert response.json() == {"status": "unavailable"}  # no driver error text for clients
    # connect_timeout is 2 s, and Windows takes about 2 s to give up on a refused
    # connection. Without a timeout this would take 20 s or more; 5 s leaves room
    # for a slow machine.
    assert elapsed < 5
