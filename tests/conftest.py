"""Shared fixtures. Integration tests only ever touch the veriledger_test database."""

from argparse import Namespace
from collections.abc import Callable, Iterator
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import pytest
from alembic import command
from alembic.config import Config
from redis import Redis
from settlement_sql import Bank, open_bank
from sqlalchemy import URL, Connection, Engine, create_engine, make_url, text

from veriledger.config import require_env
from veriledger.db import make_engine
from veriledger.events import streams

TEST_DATABASE = "veriledger_test"
TEST_REDIS_DATABASE = 15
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
def impatient_engine(app_test_url: URL) -> Iterator[Engine]:
    """The app role with a 1.5 s statement timeout, where the real one is 10 s, and the
    least working memory PostgreSQL allows: a plan whose cost depends on what fits in
    memory then shows it on small data."""
    options = "-c statement_timeout=1500 -c work_mem=64kB"
    engine = create_engine(app_test_url, connect_args={"options": options})
    yield engine
    engine.dispose()


@pytest.fixture(scope="session")
def redis_test_url() -> str:
    """The configured Redis, pointed at the test database."""
    parts = urlsplit(require_env("VERILEDGER_REDIS_URL"))
    return urlunsplit(parts._replace(path=f"/{TEST_REDIS_DATABASE}", query=""))


@pytest.fixture
def redis_client(redis_test_url: str) -> Iterator[Redis]:
    client = streams.connect(redis_test_url)
    # The tests flush what they use: refuse any other database.
    if client.connection_pool.connection_kwargs.get("db") != TEST_REDIS_DATABASE:
        raise RuntimeError("refusing to flush a Redis database other than the test one")
    client.flushdb()
    yield client
    client.flushdb()
    client.close()


@pytest.fixture
def delivery(app_engine: Engine, redis_client: Redis) -> Redis:
    """An empty Redis and no open events, so a test sees only the events it creates."""
    with app_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE outbox_events SET processed_at = now() "
                "WHERE processed_at IS NULL AND dead_lettered_at IS NULL"
            )
        )
    return redis_client


@pytest.fixture
def admin_conn(admin_engine: Engine) -> Iterator[Connection]:
    """An admin connection whose work, including DDL, is always rolled back."""
    with admin_engine.connect() as conn:
        transaction = conn.begin()
        try:
            yield conn
        finally:
            transaction.rollback()


@pytest.fixture
def bank(admin_engine: Engine) -> Bank:
    """An external account with settlement terms, committed. Only the admin role writes
    terms."""
    with admin_engine.begin() as conn:
        return open_bank(conn)
