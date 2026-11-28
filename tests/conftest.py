"""Shared fixtures. Integration tests only ever touch the veriledger_test database."""

from argparse import Namespace
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import URL, Connection, Engine, make_url

from veriledger.config import require_env
from veriledger.db import make_engine

TEST_DATABASE = "veriledger_test"
ALEMBIC_INI = Path(__file__).resolve().parents[1] / "alembic.ini"


@pytest.fixture(scope="session")
def app_test_url() -> URL:
    """The restricted app role, pointed at the test database."""
    return make_url(require_env("VERILEDGER_DATABASE_URL")).set(database=TEST_DATABASE)


@pytest.fixture(scope="session")
def admin_test_url() -> URL:
    """The migration (admin) role, pointed at the test database."""
    return make_url(require_env("VERILEDGER_MIGRATIONS_DATABASE_URL")).set(database=TEST_DATABASE)


@pytest.fixture(scope="session")
def alembic_config(admin_test_url: URL) -> Iterator[Callable[..., Config]]:
    """Build an Alembic config bound to the test database; arguments are `-x` values."""
    # Migrations run here may drop tables that hold data: refuse any other database.
    if admin_test_url.database != TEST_DATABASE:
        raise RuntimeError("refusing to run test migrations outside the test database")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv(
            "VERILEDGER_MIGRATIONS_DATABASE_URL",
            admin_test_url.render_as_string(hide_password=False),
        )

        def build(*x_args: str) -> Config:
            return Config(str(ALEMBIC_INI), cmd_opts=Namespace(x=list(x_args)))

        yield build


@pytest.fixture(scope="session")
def migrated_db(alembic_config: Callable[..., Config]) -> None:
    """Rebuild the schema from nothing once per run, so no run inherits old rows."""
    config = alembic_config("allow_data_loss=true")
    command.downgrade(config, "base")
    command.upgrade(config, "head")


@pytest.fixture(scope="session")
def app_engine(migrated_db: None, app_test_url: URL) -> Iterator[Engine]:
    engine = make_engine(app_test_url)
    yield engine
    engine.dispose()


@pytest.fixture(scope="session")
def admin_engine(migrated_db: None, admin_test_url: URL) -> Iterator[Engine]:
    engine = make_engine(admin_test_url)
    yield engine
    engine.dispose()


@pytest.fixture
def admin_conn(admin_engine: Engine) -> Iterator[Connection]:
    """An admin connection whose work, including DDL, is always rolled back."""
    with admin_engine.connect() as conn:
        transaction = conn.begin()
        try:
            yield conn
        finally:
            transaction.rollback()
