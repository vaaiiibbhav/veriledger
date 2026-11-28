from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from ledger_sql import credit, debit, inr, open_account, post, wait_for
from sqlalchemy import Engine, text

from veriledger.ledger import service

# Functions with their source and grants, and every relation and column with its
# grants: what a downgrade must put back exactly.
SCHEMA = text(
    """
    SELECT 'function ' || p.proname || ' ' || coalesce(p.proacl::text, '') || ' ' || p.prosrc
      FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
     WHERE n.nspname = 'public'
    UNION ALL
    SELECT 'relation ' || c.relname || ' '
           || array_to_string(ARRAY(SELECT unnest(c.relacl)::text ORDER BY 1), ',')
      FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE n.nspname = 'public'
    UNION ALL
    SELECT 'column ' || c.relname || '.' || a.attname || ' '
           || array_to_string(ARRAY(SELECT unnest(a.attacl)::text ORDER BY 1), ',')
      FROM pg_attribute a
      JOIN pg_class c ON c.oid = a.attrelid
      JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE n.nspname = 'public' AND a.attnum > 0 AND NOT a.attisdropped
    """
)


def current_revisions(engine: Engine) -> list[str]:
    with engine.connect() as conn:
        return list(conn.execute(text("SELECT version_num FROM alembic_version")).scalars())


def schema(engine: Engine) -> list[str]:
    with engine.connect() as conn:
        return sorted(conn.execute(SCHEMA).scalars())


def test_each_downgrade_exactly_undoes_its_upgrade(
    alembic_config: Callable[..., Config], admin_engine: Engine
) -> None:
    config = alembic_config("allow_data_loss=true")
    revisions = [r.revision for r in ScriptDirectory.from_config(config).walk_revisions()][::-1]

    command.downgrade(config, "base")
    previous = "base"
    for revision in revisions:
        before = schema(admin_engine)
        command.upgrade(config, revision)
        command.downgrade(config, previous)
        assert schema(admin_engine) == before, f"downgrading {revision} changed the schema"
        command.upgrade(config, revision)
        previous = revision

    assert current_revisions(admin_engine) == [revisions[-1]]
    command.check(config)  # raises if the models and the migrations disagree


@pytest.fixture(autouse=True)
def fresh_connections(app_engine: Engine, admin_engine: Engine) -> Iterator[None]:
    """These tests drop and recreate types. Pooled connections may hold statements that
    psycopg prepared against the old ones, so later tests get new connections."""
    yield
    app_engine.dispose()
    admin_engine.dispose()


@pytest.fixture
def rebuild(
    alembic_config: Callable[..., Config], app_engine: Engine, admin_engine: Engine
) -> Callable[..., None]:
    def run(revision: str = "head") -> None:
        command.downgrade(alembic_config("allow_data_loss=true"), "base")
        command.upgrade(alembic_config(), revision)
        app_engine.dispose()
        admin_engine.dispose()

    return run


@pytest.mark.parametrize("table", ["account", "journal_entry", "idempotency_key"])
def test_downgrade_refuses_to_drop_rows_without_opting_in(
    alembic_config: Callable[..., Config],
    rebuild: Callable[..., None],
    admin_engine: Engine,
    app_engine: Engine,
    table: str,
) -> None:
    """Each table's guard on its own: only `table` and the tables it needs hold rows."""
    rebuild()
    with app_engine.begin() as conn:
        a, b = open_account(conn, allow_negative=True), open_account(conn, allow_negative=True)
        if table == "journal_entry":
            post(conn, [debit(a, 1), credit(b, 1)])  # an entry without a claim
    if table == "idempotency_key":
        service.post_entry(
            app_engine,
            client_id="tests",
            idempotency_key=str(uuid4()),
            actor="tests",
            description="kept",
            lines=[service.debit(a, inr(1)), service.credit(b, inr(1))],
        )
    head = current_revisions(admin_engine)

    with pytest.raises(RuntimeError, match=f"{table} has rows"):
        command.downgrade(alembic_config(), "base")

    assert current_revisions(admin_engine) == head  # one transaction: nothing was dropped


def test_downgrade_sees_rows_committed_while_it_waits(
    alembic_config: Callable[..., Config],
    rebuild: Callable[..., None],
    admin_engine: Engine,
    app_engine: Engine,
) -> None:
    """The guard locks the table before it looks, so a posting that commits during
    the downgrade is counted, not silently dropped with the table."""
    rebuild("0002")
    waiting_on_account = text(
        "SELECT EXISTS (SELECT 1 FROM pg_locks "
        "WHERE relation = 'account'::regclass AND NOT granted)"
    )

    def downgrade_is_waiting() -> bool:
        with admin_engine.connect() as conn:
            return bool(conn.execute(waiting_on_account).scalar())

    try:
        with ThreadPoolExecutor(max_workers=1) as pool, app_engine.connect() as writer:
            open_account(writer)  # not committed yet: the row is invisible
            downgrade = pool.submit(command.downgrade, alembic_config(), "0001")
            assert wait_for(downgrade_is_waiting)
            writer.commit()
            with pytest.raises(RuntimeError, match="account has rows"):
                downgrade.result(timeout=20)
    finally:
        command.upgrade(alembic_config(), "head")
