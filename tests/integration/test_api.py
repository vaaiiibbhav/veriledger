"""The HTTP API: authentication, validation, idempotency, reads and error shape."""

import json
import logging
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Any
from uuid import UUID, uuid4

import pytest
from api_helpers import bearer, payload
from delivery_helpers import work
from fastapi.testclient import TestClient
from httpx2 import Response
from ledger_sql import funded_wallet, inr, open_account
from redis import Redis
from sqlalchemy import URL, Connection, Engine, make_url, text

from veriledger import ops
from veriledger.api import routes
from veriledger.app import create_app
from veriledger.config import Settings
from veriledger.events import consumer, relay
from veriledger.events.posting import POSTING
from veriledger.ledger import service


@pytest.fixture(scope="module")
def client(migrated_db: None, app_test_url: URL, redis_test_url: str) -> Iterator[TestClient]:
    app = create_app(Settings(app_test_url, redis_test_url))
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


@pytest.fixture
def key(admin_engine: Engine) -> dict[str, str]:
    return bearer(admin_engine)


@pytest.fixture
def accounts(app_engine: Engine) -> tuple[UUID, UUID]:
    """A wallet holding 100 and an empty second wallet."""
    with app_engine.begin() as conn:
        wallet, _ = funded_wallet(conn, 100)
        return wallet, open_account(conn)


def submit(
    client: TestClient,
    headers: dict[str, str],
    body: dict[str, Any],
    idempotency_key: str | None = None,
) -> Response:
    headers = headers | {"Idempotency-Key": idempotency_key or str(uuid4())}
    return client.post("/v1/transactions", json=body, headers=headers)


def assert_problem(response: Response, status: int, code: str) -> dict[str, Any]:
    assert response.status_code == status, response.text
    assert response.headers["content-type"] == "application/problem+json"
    body: dict[str, Any] = response.json()
    assert (body["status"], body["code"]) == (status, code)
    assert body["trace_id"]
    for leak in ("psycopg", "sqlalchemy", "Traceback", "SELECT ", "INSERT "):
        assert leak not in response.text
    return body


def payments_with_ref(engine: Engine, external_ref: str) -> int:
    with engine.connect() as conn:
        count: int = conn.execute(
            text("SELECT count(*) FROM payment_transaction WHERE external_ref = :ref"),
            {"ref": external_ref},
        ).scalar_one()
    return count


# --- accepting and reading payments --------------------------------------------------


def test_a_submission_is_accepted_and_can_be_followed_to_settlement(
    client: TestClient,
    app_engine: Engine,
    delivery: Redis,
    key: dict[str, str],
    accounts: tuple[UUID, UUID],
) -> None:
    body = payload(accounts)
    accepted = submit(client, key, body)
    assert accepted.status_code == 202, accepted.text
    payment = accepted.json()["id"]
    assert accepted.json()["state"] == "ACCEPTED"
    assert accepted.headers["location"] == f"/v1/transactions/{payment}"

    before = client.get(accepted.headers["location"], headers=key).json()
    assert (before["state"], before["entry_id"], before["error_code"]) == ("ACCEPTED", None, None)
    assert [h["state"] for h in before["history"]] == ["ACCEPTED"]
    for field, value in body.items():
        assert before[field] == value

    relay.publish_pending(app_engine, delivery, batch=1000)
    while work(app_engine, delivery):
        pass

    after = client.get(accepted.headers["location"], headers=key).json()
    assert after["state"] == "AWAITING_SETTLEMENT"
    assert [h["state"] for h in after["history"]] == ["ACCEPTED", "AWAITING_SETTLEMENT"]
    wallet = client.get(f"/v1/accounts/{accounts[0]}/balance", headers=key).json()
    assert wallet == {"account_id": str(accounts[0]), "currency": "INR", "balance_minor": 60}
    lines = client.get(f"/v1/accounts/{accounts[1]}/ledger", headers=key).json()
    assert [(x["entry_id"], x["direction"], x["amount_minor"]) for x in lines["lines"]] == [
        (after["entry_id"], "CREDIT", 40)
    ]
    assert lines["next_after"] is None


def test_a_replay_returns_the_same_payment_with_its_current_state(
    client: TestClient,
    app_engine: Engine,
    delivery: Redis,
    key: dict[str, str],
    accounts: tuple[UUID, UUID],
) -> None:
    body, idempotency_key = payload(accounts), str(uuid4())
    first = submit(client, key, body, idempotency_key)
    relay.publish_pending(app_engine, delivery, batch=1000)
    while work(app_engine, delivery):
        pass
    again = submit(client, key, body, idempotency_key)
    assert again.status_code == 202
    assert again.json() == {"id": first.json()["id"], "state": "AWAITING_SETTLEMENT"}
    assert payments_with_ref(app_engine, body["external_ref"]) == 1


def test_fifty_identical_requests_at_once_make_one_payment(
    client: TestClient, app_engine: Engine, key: dict[str, str], accounts: tuple[UUID, UUID]
) -> None:
    body, idempotency_key, count = payload(accounts), str(uuid4()), 50
    together = threading.Barrier(count)

    def one(_: int) -> Response:
        together.wait(timeout=30)
        return submit(client, key, body, idempotency_key)

    with ThreadPoolExecutor(max_workers=count) as pool:
        responses = list(pool.map(one, range(count)))
    assert {r.status_code for r in responses} == {202}
    assert len({r.json()["id"] for r in responses}) == 1
    assert payments_with_ref(app_engine, body["external_ref"]) == 1  # so 49 were replays


def test_conflicting_requests_get_409(
    client: TestClient, key: dict[str, str], accounts: tuple[UUID, UUID]
) -> None:
    body, idempotency_key = payload(accounts), str(uuid4())
    submit(client, key, body, idempotency_key)
    changed = submit(client, key, body | {"amount_minor": 41}, idempotency_key)
    assert_problem(changed, 409, "IDEMPOTENCY_CONFLICT")
    assert_problem(submit(client, key, body), 409, "DUPLICATE_EXTERNAL_REF")


@pytest.mark.parametrize(
    "changes",
    [{"currency": "USD"}, {"credit_account_id": str(uuid4())}],
    ids=["wrong currency", "unknown account"],
)
def test_accounts_must_exist_in_the_payments_currency(
    client: TestClient,
    key: dict[str, str],
    accounts: tuple[UUID, UUID],
    changes: dict[str, str],
) -> None:
    refused = submit(client, key, payload(accounts, **changes))
    assert_problem(refused, 422, "ACCOUNT_CURRENCY_MISMATCH")


def test_the_ledger_is_paged_by_line_id(
    client: TestClient, app_engine: Engine, key: dict[str, str]
) -> None:
    with app_engine.begin() as conn:
        wallet, cash = funded_wallet(conn, 100)
    for amount in (1, 2, 3):
        service.post_entry(
            app_engine,
            client_id="tests",
            idempotency_key=str(uuid4()),
            actor="tests",
            description=f"top up {amount}",
            lines=[service.debit(cash, inr(amount)), service.credit(wallet, inr(amount))],
        )
    url, seen, after = f"/v1/accounts/{wallet}/ledger", [], 0
    for _ in range(3):
        page = client.get(url, params={"limit": 2, "after": after}, headers=key).json()
        seen += [line["amount_minor"] for line in page["lines"]]
        if page["next_after"] is None:
            break
        after = page["next_after"]
    assert seen == [100, 1, 2, 3]


def test_one_clients_payment_is_invisible_to_another(
    client: TestClient,
    admin_engine: Engine,
    key: dict[str, str],
    accounts: tuple[UUID, UUID],
) -> None:
    payment = submit(client, key, payload(accounts)).json()["id"]
    other = bearer(admin_engine)
    assert_problem(client.get(f"/v1/transactions/{payment}", headers=other), 404, "NOT_FOUND")


@pytest.mark.parametrize(
    ("path", "code"),
    [
        ("/v1/transactions/{id}", "NOT_FOUND"),
        ("/v1/accounts/{id}/balance", "ACCOUNT_NOT_FOUND"),
        ("/v1/accounts/{id}/ledger", "ACCOUNT_NOT_FOUND"),
        ("/v1/nothing/{id}", "NOT_FOUND"),
    ],
)
def test_unknown_things_are_404(
    client: TestClient, key: dict[str, str], path: str, code: str
) -> None:
    assert_problem(client.get(path.format(id=uuid4()), headers=key), 404, code)


# --- authentication ------------------------------------------------------------------


ROUTES = [
    ("POST", "/v1/transactions"),
    ("GET", f"/v1/transactions/{UUID(int=1)}"),
    ("GET", f"/v1/accounts/{UUID(int=1)}/balance"),
    ("GET", f"/v1/accounts/{UUID(int=1)}/ledger"),
]


@pytest.mark.parametrize(("method", "path"), ROUTES)
def test_every_v1_route_needs_a_key(client: TestClient, method: str, path: str) -> None:
    response = client.request(method, path)
    assert_problem(response, 401, "UNAUTHENTICATED")
    assert response.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize(
    "header",
    ["Bearer", "Bearer nonsense", "Basic dXNlcjpwYXNz", "Bearer vl_0000000000000000_" + "0" * 64],
    ids=["empty", "malformed", "wrong scheme", "unknown key"],
)
def test_a_bad_credential_is_401(client: TestClient, header: str) -> None:
    response = client.get(ROUTES[1][1], headers={"Authorization": header})
    assert_problem(response, 401, "UNAUTHENTICATED")


def test_a_wrong_secret_for_a_real_key_is_401(client: TestClient, key: dict[str, str]) -> None:
    token = key["Authorization"]
    forged = token[:-1] + ("0" if token[-1] != "0" else "1")
    response = client.get(ROUTES[1][1], headers={"Authorization": forged})
    assert_problem(response, 401, "UNAUTHENTICATED")


def test_a_revoked_key_stops_working_at_once(
    client: TestClient, admin_engine: Engine, accounts: tuple[UUID, UUID]
) -> None:
    headers = bearer(admin_engine)
    url = f"/v1/accounts/{accounts[0]}/balance"
    assert client.get(url, headers=headers).status_code == 200
    key_id = headers["Authorization"].split("_")[1]
    assert ops.revoke_key(admin_engine, key_id)
    assert_problem(client.get(url, headers=headers), 401, "UNAUTHENTICATED")


def test_a_key_does_only_what_its_scopes_allow(
    client: TestClient, admin_engine: Engine, accounts: tuple[UUID, UUID]
) -> None:
    reader = bearer(admin_engine, scopes=("read",))
    writer = bearer(admin_engine, scopes=("transactions:write",))
    assert_problem(submit(client, reader, payload(accounts)), 403, "FORBIDDEN")
    url = f"/v1/accounts/{accounts[0]}/balance"
    assert_problem(client.get(url, headers=writer), 403, "FORBIDDEN")
    assert client.get(url, headers=reader).status_code == 200


def test_authentication_comes_before_field_validation(client: TestClient) -> None:
    """A body that is not JSON at all is refused before the key is looked at."""
    response = client.post("/v1/transactions", json={"nonsense": True})
    assert_problem(response, 401, "UNAUTHENTICATED")


# --- validation ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "changes",
    [
        {"amount_minor": 40.0},
        {"amount_minor": "40"},
        {"amount_minor": True},
        {"amount_minor": 0},
        {"amount_minor": -1},
        {"amount_minor": 2**63},
        {"amount_minor": 10**12 + 1},  # over the largest amount a payment may carry
        {"currency": "inr"},
        {"currency": "RUPEE"},
        {"kind": "REFUND"},
        {"kind": "PAYOUT"},
        {"unexpected": 1},
        {"external_ref": ""},
        {"external_ref": "   "},
        {"external_ref": "x" * 256},
        {"external_ref": "two\nlines"},
        {"external_ref": 7},
        {"counterparty_ref": " "},
        {"description": "nul\x00byte"},
        {"description": "lone \ud800 surrogate"},
        {"description": "d" * 1001},
        {"debit_account_id": "not-a-uuid"},
        {"bad\ud800key": 1},
    ],
    ids=repr,
)
def test_invalid_bodies_are_422_and_store_nothing(
    client: TestClient,
    app_engine: Engine,
    key: dict[str, str],
    accounts: tuple[UUID, UUID],
    changes: dict[str, object],
) -> None:
    body = payload(accounts) | changes
    response = client.post(
        "/v1/transactions",
        content=json.dumps(body).encode(),  # escapes surrogates, which json= cannot
        headers=key | {"Idempotency-Key": str(uuid4()), "Content-Type": "application/json"},
    )
    problem = assert_problem(response, 422, "INVALID_REQUEST")
    assert problem["errors"]
    if isinstance(body.get("external_ref"), str) and body["external_ref"].startswith("ref-"):
        assert payments_with_ref(app_engine, body["external_ref"]) == 0


def test_a_payment_needs_two_different_accounts(
    client: TestClient, key: dict[str, str], accounts: tuple[UUID, UUID]
) -> None:
    same = (accounts[0], accounts[0])
    assert_problem(submit(client, key, payload(same)), 422, "INVALID_REQUEST")


def test_a_payout_with_a_counterparty_is_accepted(
    client: TestClient, key: dict[str, str], accounts: tuple[UUID, UUID]
) -> None:
    body = payload(accounts, kind="PAYOUT", counterparty_ref="vendor-9")
    assert submit(client, key, body).status_code == 202


@pytest.mark.parametrize("idempotency_key", [None, "", "   ", "k" * 256])
def test_the_idempotency_key_header_is_required_and_bounded(
    client: TestClient,
    key: dict[str, str],
    accounts: tuple[UUID, UUID],
    idempotency_key: str | None,
) -> None:
    headers = dict(key)
    if idempotency_key is not None:
        headers["Idempotency-Key"] = idempotency_key
    response = client.post("/v1/transactions", json=payload(accounts), headers=headers)
    assert_problem(response, 422, "INVALID_REQUEST")


def test_invalid_json_is_422(client: TestClient, key: dict[str, str]) -> None:
    response = client.post(
        "/v1/transactions",
        content=b'{"amount_minor": ',
        headers=key | {"Idempotency-Key": "k", "Content-Type": "application/json"},
    )
    assert_problem(response, 422, "INVALID_REQUEST")


def test_validation_errors_do_not_echo_the_input(
    client: TestClient, key: dict[str, str], accounts: tuple[UUID, UUID]
) -> None:
    response = submit(client, key, payload(accounts, amount_minor="MARKER-VALUE"))
    assert "MARKER-VALUE" not in response.text


def test_a_made_up_field_name_cannot_inflate_the_error(
    client: TestClient, key: dict[str, str], accounts: tuple[UUID, UUID]
) -> None:
    many_long = {f"{n}-" + "k" * 500: 1 for n in range(25)}
    response = submit(client, key, payload(accounts) | many_long)
    problem = assert_problem(response, 422, "INVALID_REQUEST")
    assert len(problem["errors"]) == 20
    assert all(len(part) <= 100 for error in problem["errors"] for part in error["location"])


@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": 201}, {"after": -1}])
def test_ledger_paging_parameters_are_bounded(
    client: TestClient,
    key: dict[str, str],
    accounts: tuple[UUID, UUID],
    params: dict[str, int],
) -> None:
    response = client.get(f"/v1/accounts/{accounts[0]}/ledger", params=params, headers=key)
    assert_problem(response, 422, "INVALID_REQUEST")


def test_a_large_body_is_413(client: TestClient, key: dict[str, str]) -> None:
    response = client.post(
        "/v1/transactions",
        content=b"x" * (16 * 1024 + 1),
        headers=key | {"Idempotency-Key": "k", "Content-Type": "application/json"},
    )
    assert_problem(response, 413, "BODY_TOO_LARGE")


# --- failures ------------------------------------------------------------------------


def test_an_unexpected_error_is_a_500_that_says_nothing_and_logs_everything(
    client: TestClient,
    key: dict[str, str],
    accounts: tuple[UUID, UUID],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def explode(*_: object, **__: object) -> None:
        raise RuntimeError("SECRET-INTERNAL-DETAIL")

    monkeypatch.setattr(routes, "submit_payment", explode)
    with caplog.at_level(logging.ERROR):
        response = submit(client, key, payload(accounts))
    problem = assert_problem(response, 500, "INTERNAL_ERROR")
    assert "SECRET" not in response.text
    assert "SECRET-INTERNAL-DETAIL" in caplog.text
    assert problem["trace_id"] in caplog.text


def test_with_the_database_down_requests_are_503(redis_test_url: str) -> None:
    down = Settings(make_url("postgresql+psycopg://nobody:x@127.0.0.1:1/none"), redis_test_url)
    with TestClient(create_app(down), raise_server_exceptions=False) as client:
        headers = {"Authorization": "Bearer vl_0000000000000000_" + "0" * 64}
        response = client.get(ROUTES[1][1], headers=headers)
    assert_problem(response, 503, "DEPENDENCY_UNAVAILABLE")


def test_with_redis_down_payments_are_still_accepted(
    app_test_url: URL,
    app_engine: Engine,
    key: dict[str, str],
    accounts: tuple[UUID, UUID],
) -> None:
    no_redis = Settings(app_test_url, "redis://127.0.0.1:1/15")
    with TestClient(create_app(no_redis)) as client:
        accepted = submit(client, key, payload(accounts))
        metrics = client.get("/metrics")
    assert accepted.status_code == 202
    with app_engine.connect() as conn:
        published = conn.execute(
            text("SELECT published_at FROM outbox_events WHERE aggregate_id = :id"),
            {"id": accepted.json()["id"]},
        ).scalar_one()
    assert published is None  # the event waits
    assert metrics.status_code == 200
    assert "veriledger_redis_up 0" in metrics.text


# --- metrics -------------------------------------------------------------------------


def metrics_of(client: TestClient) -> dict[str, float]:
    response = client.get("/metrics")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    samples = (line for line in response.text.splitlines() if not line.startswith("#"))
    return {name: float(value) for name, value in (s.rsplit(" ", 1) for s in samples)}


LAG = 'veriledger_stream_lag{stream="vl:txn.accepted",group="cg:posting"}'
PENDING = 'veriledger_stream_pending{stream="vl:txn.accepted",group="cg:posting"}'


def broken(_: Connection, __: UUID) -> None:
    raise RuntimeError("planted failure")


def fail_one_message(engine: Engine, redis: Redis) -> None:
    """Take one message (the unacknowledged one, if any) and fail to handle it."""
    failing = replace(POSTING, handle=broken)
    taken = consumer.consume_once(
        engine, redis, failing, consumer="planter", block_ms=100, reclaim_idle_ms=0, batch=1
    )
    assert taken == 1


def test_metrics_report_a_planted_backlog_and_dead_letter(
    client: TestClient, app_engine: Engine, delivery: Redis, key: dict[str, str]
) -> None:
    with app_engine.begin() as conn:  # no funding entries, so only payment events
        pairs = [(open_account(conn, allow_negative=True), open_account(conn)) for _ in range(3)]
    dead_before = metrics_of(client)["veriledger_outbox_dead_lettered"]
    for pair in pairs:
        assert submit(client, key, payload(pair)).status_code == 202

    waiting = metrics_of(client)
    assert waiting["veriledger_outbox_unpublished"] == 3
    assert waiting["veriledger_outbox_unprocessed"] == 3
    assert waiting["veriledger_outbox_oldest_unpublished_seconds"] > 0
    assert waiting["veriledger_dlq_length"] == 0

    relay.publish_pending(app_engine, delivery)
    fail_one_message(app_engine, delivery)
    queued = metrics_of(client)
    assert (queued[LAG], queued[PENDING], queued["veriledger_redis_up"]) == (2, 1, 1)
    assert queued["veriledger_outbox_unpublished"] == 0

    for _ in range(consumer.MAX_ATTEMPTS - 1):
        fail_one_message(app_engine, delivery)
    dead = metrics_of(client)
    assert (dead[LAG], dead[PENDING], dead["veriledger_dlq_length"]) == (2, 0, 1)
    assert dead["veriledger_outbox_dead_lettered"] == dead_before + 1
