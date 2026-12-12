"""The public demo page: off unless configured, read-only, and limited to one client."""

from collections.abc import Iterator
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from ledger_sql import Payment, insert_payment, open_account, post, set_state
from sqlalchemy import URL, Connection, Engine, text

from veriledger.app import create_app
from veriledger.config import Settings
from veriledger.demo import routes, traffic


def demo_client(app_test_url: URL, redis_test_url: str, client_id: str | None) -> TestClient:
    return TestClient(create_app(Settings(app_test_url, redis_test_url, client_id)))


@pytest.fixture
def demo_id() -> str:
    return f"demo-{uuid4()}"


@pytest.fixture
def client(
    migrated_db: None, app_test_url: URL, redis_test_url: str, demo_id: str
) -> Iterator[TestClient]:
    with demo_client(app_test_url, redis_test_url, demo_id) as client:
        yield client


def accepted(conn: Connection, client_id: str, **changes: object) -> Payment:
    debit_account = open_account(conn, allow_negative=True)
    credit_account = open_account(conn, allow_negative=True)
    payment = insert_payment(
        conn,
        client_id=client_id,
        debit_account_id=debit_account,
        credit_account_id=credit_account,
        **changes,
    )
    return Payment(payment, debit_account, credit_account, 100)


def posted_and_flagged(app_engine: Engine, client_id: str) -> tuple[UUID, UUID]:
    """A posted payout with a rule flag. Returns the payment and its entry."""
    with app_engine.begin() as conn:
        payment = accepted(conn, client_id, kind="PAYOUT", counterparty_ref="vendor-1")
        entry = post(conn, payment.lines, payment=payment.id)
        set_state(conn, payment.id, "AWAITING_SETTLEMENT")
    with app_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO reconciliation_anomalies (source, rule_code, rule_version, "
                "entry_id, evidence) VALUES ('RULE', 'DUPLICATE_PAYOUT', 1, :entry, '{}')"
            ),
            {"entry": entry},
        )
    return payment.id, entry


def test_without_a_demo_client_there_is_no_demo(
    migrated_db: None, app_test_url: URL, redis_test_url: str
) -> None:
    with demo_client(app_test_url, redis_test_url, None) as client:
        for path in ("/demo/", "/demo/activity", "/demo/app.js"):
            assert client.get(path).status_code == 404


def test_the_page_and_its_files_are_served_under_a_strict_policy(client: TestClient) -> None:
    for path, media_type in [
        ("/demo/", "text/html"),
        ("/demo/app.js", "text/javascript"),
        ("/demo/style.css", "text/css"),
        ("/demo/activity", "application/json"),
    ]:
        response = client.get(path)
        assert response.status_code == 200, path
        assert response.headers["content-type"].startswith(media_type)
        policy = response.headers["content-security-policy"]
        assert "default-src 'none'" in policy
        assert "script-src 'self'" in policy
        assert "'unsafe-inline'" not in policy
        assert response.headers["x-content-type-options"] == "nosniff"


def test_the_demo_is_not_in_the_api_schema(client: TestClient) -> None:
    assert not [p for p in client.get("/openapi.json").json()["paths"] if p.startswith("/demo")]


def test_activity_shows_a_posted_payment_with_its_lines_and_flags(
    client: TestClient, app_engine: Engine, demo_id: str
) -> None:
    posted_and_flagged(app_engine, demo_id)
    (shown,) = client.get("/demo/activity").json()["payments"]
    assert shown["kind"] == "PAYOUT"
    assert shown["state"] == "AWAITING_SETTLEMENT"
    assert shown["counterparty"] == "vendor-1"
    assert shown["posted_at"] is not None
    assert sorted(line["direction"] for line in shown["lines"]) == ["CREDIT", "DEBIT"]
    assert {line["amount_minor"] for line in shown["lines"]} == {100}
    assert shown["flags"] == ["DUPLICATE_PAYOUT"]


def test_activity_shows_a_rejected_payment_with_its_reason_and_no_lines(
    client: TestClient, app_engine: Engine, demo_id: str
) -> None:
    with app_engine.begin() as conn:
        payment = accepted(conn, demo_id)
        set_state(conn, payment.id, "REJECTED", "INSUFFICIENT_FUNDS")
    (shown,) = client.get("/demo/activity").json()["payments"]
    assert (shown["state"], shown["error_code"]) == ("REJECTED", "INSUFFICIENT_FUNDS")
    assert shown["lines"] == []
    assert shown["posted_at"] is None
    assert shown["debit_account"]
    assert shown["credit_account"]


def test_activity_shows_only_the_demo_clients_payments(
    client: TestClient, app_engine: Engine, demo_id: str
) -> None:
    posted_and_flagged(app_engine, f"someone-else-{uuid4()}")
    with app_engine.begin() as conn:
        accepted(conn, demo_id)
    assert len(client.get("/demo/activity").json()["payments"]) == 1


def test_activity_shows_the_latest_payments_only(
    client: TestClient, app_engine: Engine, demo_id: str
) -> None:
    with app_engine.begin() as conn:
        for _ in range(routes.LATEST + 3):
            accepted(conn, demo_id)
    assert len(client.get("/demo/activity").json()["payments"]) == routes.LATEST


def test_activity_is_read_from_the_database_at_most_once_per_interval(
    client: TestClient, app_engine: Engine, demo_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert client.get("/demo/activity").json()["payments"] == []
    with app_engine.begin() as conn:
        accepted(conn, demo_id)
    assert client.get("/demo/activity").json()["payments"] == []  # still the cached answer
    monkeypatch.setattr(routes, "CACHE_SECONDS", 0.0)
    assert len(client.get("/demo/activity").json()["payments"]) == 1


def test_the_traffic_generator_opens_its_accounts_once(app_engine: Engine) -> None:
    first, again = traffic.open_accounts(app_engine), traffic.open_accounts(app_engine)
    assert first == again
    assert len({first.cash, *first.wallets.values()}) == 1 + len(traffic.WALLETS)
