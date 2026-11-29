"""GET /v1/risk/signals: flags, filtered by rule or payment, a page at a time."""

from collections.abc import Iterator
from uuid import UUID, uuid4

import pytest
import seeding
from api_helpers import bearer
from fastapi.testclient import TestClient
from risk_helpers import accounts, at
from sqlalchemy import URL, Engine, text

from veriledger.app import create_app
from veriledger.config import Settings
from veriledger.risk import engine

SIGNALS = "/v1/risk/signals"


@pytest.fixture(scope="module")
def client(migrated_db: None, app_test_url: URL, redis_test_url: str) -> Iterator[TestClient]:
    app = create_app(Settings(app_test_url, redis_test_url))
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


@pytest.fixture
def key(admin_engine: Engine) -> dict[str, str]:
    return bearer(admin_engine, scopes=("read",))


@pytest.fixture
def flagged(admin_engine: Engine, app_engine: Engine) -> tuple[UUID, UUID, UUID]:
    """A repeat payout with a rule flag and a model flag. Returns the flagged payment,
    its entry and the entry it repeats."""
    pair = accounts(app_engine)
    payouts = [seeding.Payout(*pair, at(s), amount_minor=500) for s in (0, 300)]
    first, second = seeding.seed(admin_engine, payouts)
    with app_engine.begin() as conn:
        engine.evaluate(conn, second)
        conn.execute(
            text(
                "INSERT INTO reconciliation_anomalies (source, anomaly_score, entry_id, "
                "evidence) VALUES ('MODEL', 0.75, :entry, '{\"threshold\": 0.7}')"
            ),
            {"entry": second},
        )
        payment: UUID = conn.execute(
            text("SELECT transaction_id FROM journal_entry WHERE id = :id"), {"id": second}
        ).scalar_one()
    return payment, second, first


def test_a_payments_flags_are_listed_with_what_explains_them(
    client: TestClient, key: dict[str, str], flagged: tuple[UUID, UUID, UUID]
) -> None:
    payment, entry, related = flagged
    response = client.get(SIGNALS, params={"payment_id": str(payment)}, headers=key)
    assert response.status_code == 200, response.text
    body = response.json()
    rule, model = body["signals"]
    assert body["next_after"] is None
    assert rule | {"id": 0, "detected_at": "", "evidence": {}} == {
        "id": 0,
        "source": "RULE",
        "rule_code": "DUPLICATE_PAYOUT",
        "rule_version": 1,
        "anomaly_score": None,
        "entry_id": str(entry),
        "payment_id": str(payment),
        "related_entry_id": str(related),
        "evidence": {},
        "detected_at": "",
    }
    assert rule["evidence"]["params"] == {"window_seconds": 600}
    assert (model["source"], model["rule_code"], model["anomaly_score"]) == ("MODEL", None, 0.75)
    assert model["evidence"] == {"threshold": 0.7}
    assert rule["id"] < model["id"]


def test_flags_can_be_filtered_by_rule(
    client: TestClient, key: dict[str, str], flagged: tuple[UUID, UUID, UUID]
) -> None:
    payment = str(flagged[0])
    repeat = {"payment_id": payment, "rule": "DUPLICATE_PAYOUT"}
    spike = {"payment_id": payment, "rule": "VELOCITY_SPIKE"}
    assert [
        s["rule_code"] for s in client.get(SIGNALS, params=repeat, headers=key).json()["signals"]
    ] == ["DUPLICATE_PAYOUT"]
    assert client.get(SIGNALS, params=spike, headers=key).json()["signals"] == []
    everything = client.get(SIGNALS, params={"rule": "DUPLICATE_PAYOUT", "limit": 200}, headers=key)
    assert {s["rule_code"] for s in everything.json()["signals"]} == {"DUPLICATE_PAYOUT"}


def test_flags_come_a_page_at_a_time(
    client: TestClient, key: dict[str, str], flagged: tuple[UUID, UUID, UUID]
) -> None:
    query: dict[str, str | int] = {"payment_id": str(flagged[0]), "limit": 1}
    first = client.get(SIGNALS, params=query, headers=key).json()
    assert [s["source"] for s in first["signals"]] == ["RULE"]
    second = client.get(SIGNALS, params=query | {"after": first["next_after"]}, headers=key).json()
    assert [s["source"] for s in second["signals"]] == ["MODEL"]
    assert second["next_after"] is None


def test_a_payment_without_flags_has_none(client: TestClient, key: dict[str, str]) -> None:
    response = client.get(SIGNALS, params={"payment_id": str(uuid4())}, headers=key)
    assert response.json() == {"signals": [], "next_after": None}


@pytest.mark.parametrize(
    "query",
    [
        {"rule": "MADE_UP"},
        {"payment_id": "not-a-uuid"},
        {"limit": 0},
        {"limit": 201},
        {"after": -1},
        {"after": 2**63},
    ],
)
def test_a_bad_filter_is_refused(
    client: TestClient, key: dict[str, str], query: dict[str, str | int]
) -> None:
    response = client.get(SIGNALS, params=query, headers=key)
    assert (response.status_code, response.json()["code"]) == (422, "INVALID_REQUEST")


def test_reading_signals_needs_the_read_scope(client: TestClient, admin_engine: Engine) -> None:
    assert client.get(SIGNALS).status_code == 401
    writer = bearer(admin_engine, scopes=("transactions:write",))
    assert client.get(SIGNALS, headers=writer).status_code == 403
