"""Shared fixtures. Integration tests only ever touch the veriledger_test database."""

import pytest
from sqlalchemy import URL, make_url

from veriledger.config import require_env

TEST_DATABASE = "veriledger_test"


@pytest.fixture(scope="session")
def app_test_url() -> URL:
    """The restricted app role, pointed at the test database."""
    return make_url(require_env("VERILEDGER_DATABASE_URL")).set(database=TEST_DATABASE)


@pytest.fixture(scope="session")
def admin_test_url() -> URL:
    """The migration (admin) role, pointed at the test database."""
    return make_url(require_env("VERILEDGER_MIGRATIONS_DATABASE_URL")).set(database=TEST_DATABASE)
