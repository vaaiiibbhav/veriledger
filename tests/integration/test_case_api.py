"""The case endpoints (ADR-0009): scopes, the two-person rule over HTTP, idempotency,
validation and the shape of a case."""

from collections.abc import Iterator
from datetime import date, timedelta
from typing import Any
from uuid import uuid4

import pytest
from api_helpers import assert_problem, bearer
from case_helpers import case_of, settle
from fastapi.testclient import TestClient
from httpx2 import Response
from settlement_sql import Bank, Row, awaiting, india_today, open_bank, row_for
from sqlalchemy import URL, Engine, text

from veriledger.app import create_app
from veriledger.config import Settings

CASES = ("cases:read", "cases:write")


@pytest.fixture(scope="module")
def client(migrated_db: None, app_test_url: URL, redis_test_url: str) -> Iterator[TestClient]:
    app = create_app(Settings(app_test_url, redis_test_url))
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


@pytest.fixture
def bank(admin_engine: Engine) -> Bank:
    with admin_engine.begin() as conn:
        return open_bank(conn, differences=True)


@pytest.fixture
def today(app_engine: Engine) -> date:
    with app_engine.connect() as conn:
        return india_today(conn)


@pytest.fixture
def maker(admin_engine: Engine) -> dict[str, str]:
    return bearer(admin_engine, scopes=CASES)


@pytest.fixture
def checker(admin_engine: Engine) -> dict[str, str]:
    return bearer(admin_engine, scopes=CASES)


@pytest.fixture
def missing(app_engine: Engine, bank: Bank, today: date) -> int:
    """A MISSING_INTERNALLY case: a line of 55 in that names nothing."""
    return case_of(
        app_engine, settle(app_engine, bank, [Row("b-1", "IN", 55)], today), "MISSING_INTERNALLY"
    )


def propose(
    client: TestClient,
    headers: dict[str, str],
    case_id: int,
    body: dict[str, Any] | None = None,
    key: str | None = None,
) -> Response:
    return client.post(
        f"/v1/cases/{case_id}/decisions",
        json=body or {"outcome": "WRITE_OFF", "reason": "no payment of ours"},
        headers=headers | {"Idempotency-Key": key or str(uuid4())},
    )


def answer(
    client: TestClient,
    headers: dict[str, str],
    decision_id: int,
    verdict: str = "APPROVED",
    key: str | None = None,
) -> Response:
    return client.post(
        f"/v1/decisions/{decision_id}/approval",
        json={"verdict": verdict, "reason": "agreed"},
        headers=headers | {"Idempotency-Key": key or str(uuid4())},
    )


def test_a_proposal_moves_money_once_a_second_client_approves_it(
    client: TestClient, maker: dict[str, str], checker: dict[str, str], missing: int
) -> None:
    proposed = propose(client, maker, missing)
    assert proposed.status_code == 201, proposed.text
    assert proposed.headers["location"] == f"/v1/cases/{missing}"
    decision = proposed.json()
    assert (decision["case_id"], decision["needs_approval"]) == (missing, True)
    assert client.get(f"/v1/cases/{missing}", headers=checker).json()["status"] == "OPEN"

    approved = answer(client, checker, decision["id"])
    assert approved.status_code == 201, approved.text
    assert approved.json()["entry_id"] is not None

    shown = client.get(f"/v1/cases/{missing}", headers=maker).json()
    assert shown["status"] == "DECIDED"
    assert shown["subject"]["kind"] == "MISSING_INTERNALLY"
    assert (shown["subject"]["direction"], shown["subject"]["amount_minor"]) == ("IN", 55)
    [shown_decision] = shown["decisions"]
    assert shown_decision["outcome"] == "WRITE_OFF"
    assert shown_decision["approval"]["verdict"] == "APPROVED"
    assert shown_decision["approval"]["entry_id"] == approved.json()["entry_id"]


def test_the_proposer_cannot_approve_over_http(
    client: TestClient, maker: dict[str, str], missing: int
) -> None:
    decision = propose(client, maker, missing).json()
    assert_problem(answer(client, maker, decision["id"]), 403, "SECOND_PERSON_REQUIRED")


def test_another_key_of_the_same_client_is_the_same_person(
    client: TestClient, admin_engine: Engine, missing: int
) -> None:
    """ADR-0009: a client id stands for a person, so a second key does not help."""
    first = bearer(admin_engine, client_id="ops-alice", scopes=CASES)
    second = bearer(admin_engine, client_id="ops-alice", scopes=CASES)
    decision = propose(client, first, missing).json()
    assert_problem(answer(client, second, decision["id"]), 403, "SECOND_PERSON_REQUIRED")


def test_conflicts_are_409(
    client: TestClient, maker: dict[str, str], checker: dict[str, str], missing: int
) -> None:
    decision = propose(client, maker, missing).json()
    assert_problem(propose(client, checker, missing), 409, "PROPOSAL_PENDING")
    answer(client, checker, decision["id"])
    assert_problem(answer(client, checker, decision["id"]), 409, "PROPOSAL_ANSWERED")
    assert_problem(propose(client, checker, missing), 409, "CASE_DECIDED")


def test_a_replay_returns_the_same_decision_and_a_changed_one_conflicts(
    client: TestClient, maker: dict[str, str], missing: int
) -> None:
    first = propose(client, maker, missing, key="d-1")
    again = propose(client, maker, missing, key="d-1")
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.json() == first.json()
    changed = {"outcome": "WRITE_OFF", "reason": "something else"}
    assert_problem(propose(client, maker, missing, changed, key="d-1"), 409, "IDEMPOTENCY_CONFLICT")


def test_an_approval_replays(
    client: TestClient, maker: dict[str, str], checker: dict[str, str], missing: int
) -> None:
    decision = propose(client, maker, missing).json()
    first, again = (answer(client, checker, decision["id"], key="a-1") for _ in range(2))
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.json() == first.json()


def test_an_outcome_the_case_does_not_allow_is_422(
    client: TestClient, maker: dict[str, str], missing: int
) -> None:
    body = {"outcome": "FALSE_POSITIVE", "reason": "looks fine"}
    assert_problem(propose(client, maker, missing, body), 422, "OUTCOME_NOT_ALLOWED")


def test_an_outcome_that_names_a_payment_it_does_not_take_is_422(
    client: TestClient, maker: dict[str, str], missing: int
) -> None:
    body = {"outcome": "WRITE_OFF", "payment_id": str(uuid4()), "reason": "no payment"}
    assert_problem(propose(client, maker, missing, body), 422, "OUTCOME_NOT_ALLOWED")


def test_a_label_takes_no_approval_over_http(
    client: TestClient,
    app_engine: Engine,
    maker: dict[str, str],
    checker: dict[str, str],
    bank: Bank,
    today: date,
) -> None:
    with app_engine.begin() as conn:
        payment = awaiting(conn, bank)
    batch = settle(app_engine, bank, [row_for(payment)], today + timedelta(days=5))
    label = propose(
        client,
        maker,
        case_of(app_engine, batch, "LATE_SETTLEMENT"),
        {"outcome": "ACKNOWLEDGED", "reason": "late"},
    ).json()
    assert label["needs_approval"] is False
    assert_problem(answer(client, checker, label["id"]), 422, "NOT_A_PROPOSAL")


def test_unknown_cases_and_decisions_are_404(client: TestClient, maker: dict[str, str]) -> None:
    assert_problem(client.get("/v1/cases/999999999", headers=maker), 404, "CASE_NOT_FOUND")
    assert_problem(propose(client, maker, 999_999_999), 404, "CASE_NOT_FOUND")
    assert_problem(answer(client, maker, 999_999_999), 404, "DECISION_NOT_FOUND")


@pytest.mark.parametrize("scopes", [("read", "transactions:write"), ("cases:read",)])
def test_writing_needs_the_cases_write_scope(
    client: TestClient, admin_engine: Engine, missing: int, scopes: tuple[str, ...]
) -> None:
    headers = bearer(admin_engine, scopes=scopes)
    assert_problem(propose(client, headers, missing), 403, "FORBIDDEN")
    assert_problem(answer(client, headers, 1), 403, "FORBIDDEN")


def test_reading_needs_the_cases_read_scope(
    client: TestClient, admin_engine: Engine, missing: int
) -> None:
    headers = bearer(admin_engine, scopes=("read", "transactions:write", "cases:write"))
    assert_problem(client.get("/v1/cases", headers=headers), 403, "FORBIDDEN")
    assert_problem(client.get(f"/v1/cases/{missing}", headers=headers), 403, "FORBIDDEN")


@pytest.mark.parametrize(
    "body",
    [
        {"outcome": "WRITE_OFF"},
        {"outcome": "WRITE_OFF", "reason": "   "},
        {"outcome": "WRITE_OFF", "reason": "x" * 1001},
        {"outcome": "WRITE_OFF", "reason": "two\nlines"},
        {"outcome": "WRITE_OFF", "reason": 5},
        {"outcome": "SHRUG", "reason": "ok"},
        {"outcome": "MATCH_PAYMENT", "payment_id": "not-a-uuid", "reason": "ok"},
        {"outcome": "WRITE_OFF", "reason": "ok", "decided_by": "someone-else"},
    ],
    ids=[
        "no reason",
        "blank reason",
        "long reason",
        "two lines",
        "number",
        "unknown outcome",
        "bad payment",
        "made-up field",
    ],
)
def test_invalid_decisions_are_422_and_store_nothing(
    client: TestClient,
    app_engine: Engine,
    maker: dict[str, str],
    missing: int,
    body: dict[str, Any],
) -> None:
    assert_problem(propose(client, maker, missing, body), 422, "INVALID_REQUEST")
    with app_engine.connect() as conn:
        stored = conn.execute(
            text("SELECT count(*) FROM case_decision WHERE case_id = :c"), {"c": missing}
        ).scalar_one()
    assert stored == 0


def test_a_decision_needs_an_idempotency_key(
    client: TestClient, maker: dict[str, str], missing: int
) -> None:
    response = client.post(
        f"/v1/cases/{missing}/decisions",
        json={"outcome": "WRITE_OFF", "reason": "ok"},
        headers=maker,
    )
    assert_problem(response, 422, "INVALID_REQUEST")


@pytest.mark.parametrize("path", ["/v1/cases/0", "/v1/cases/abc", f"/v1/cases/{2**63}"])
def test_case_ids_are_bounded(client: TestClient, maker: dict[str, str], path: str) -> None:
    assert_problem(client.get(path, headers=maker), 422, "INVALID_REQUEST")


def test_cases_are_listed_a_page_at_a_time_and_filtered(
    client: TestClient, app_engine: Engine, maker: dict[str, str], bank: Bank, today: date
) -> None:
    rows = [Row(f"b-{n}", "IN", 50 + n) for n in range(3)]
    batch = settle(app_engine, bank, rows, today)
    with app_engine.connect() as conn:
        ours = sorted(
            conn.execute(
                text(
                    "SELECT c.id FROM review_case c JOIN reconciliation_exception x "
                    "ON x.id = c.exception_id WHERE x.batch_id = :b"
                ),
                {"b": batch},
            ).scalars()
        )
    after = ours[0] - 1
    first = client.get(
        "/v1/cases",
        params={"after": after, "limit": 2, "kind": "MISSING_INTERNALLY"},
        headers=maker,
    ).json()
    assert [c["case_id"] for c in first["cases"]] == ours[:2]
    assert first["next_after"] == ours[1]
    rest = client.get(
        "/v1/cases",
        params={"after": first["next_after"], "kind": "MISSING_INTERNALLY", "status": "OPEN"},
        headers=maker,
    ).json()
    assert ours[2] in [c["case_id"] for c in rest["cases"]]
    decided = client.get(
        "/v1/cases",
        params={"after": after, "status": "DECIDED", "kind": "MISSING_INTERNALLY"},
        headers=maker,
    ).json()
    assert not set(ours) & {c["case_id"] for c in decided["cases"]}


def test_a_case_lists_the_other_cases_on_its_payment(
    client: TestClient, app_engine: Engine, maker: dict[str, str], bank: Bank, today: date
) -> None:
    with app_engine.begin() as conn:
        payment = awaiting(conn, bank)
        entry = conn.execute(
            text("SELECT id FROM journal_entry WHERE transaction_id = :p"), {"p": payment.id}
        ).scalar_one()
        conn.execute(
            text(
                "INSERT INTO reconciliation_anomalies (source, anomaly_score, entry_id, evidence) "
                "VALUES ('MODEL', 0.9, :entry, '{\"note\": \"odd\"}')"
            ),
            {"entry": entry},
        )
    batch = settle(app_engine, bank, [row_for(payment, amount=10_000)], today)
    mismatch = case_of(app_engine, batch, "AMOUNT_MISMATCH")
    flag_case = client.get(
        "/v1/cases", params={"payment_id": str(payment.id), "kind": "RISK_FLAG"}, headers=maker
    ).json()["cases"]
    [flag] = flag_case
    shown = client.get(f"/v1/cases/{mismatch}", headers=maker).json()
    assert shown["other_cases"] == [flag["case_id"]]
    flag_shown = client.get(f"/v1/cases/{flag['case_id']}", headers=maker).json()
    assert flag_shown["subject"]["evidence"] == {"note": "odd"}
    assert flag_shown["other_cases"] == [mismatch]
