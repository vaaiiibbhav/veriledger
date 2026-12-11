from fastapi.testclient import TestClient
from sqlalchemy import URL

from veriledger.app import create_app
from veriledger.config import Settings


def test_ready_is_ok_against_the_real_database(app_test_url: URL, redis_test_url: str) -> None:
    with TestClient(create_app(Settings(app_test_url, redis_test_url))) as client:
        response = client.get("/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
