from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from ledger_sql import (
    constraint_of,
    credit,
    debit,
    inr,
    insert_payment,
    new_payment,
    open_account,
    post,
    set_state,
    wait_for,
)
from settlement_sql import insert_batch, open_bank
from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import IntegrityError

from veriledger.ledger import service

# Functions with their source and grants; every relation and column with its type and
# grants; triggers, constraints and indexes; enum labels; and the app role's settings in
# this database: what a downgrade must put back exactly.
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
           || format_type(a.atttypid, a.atttypmod) || ' ' || a.attnotnull || ' '
           || array_to_string(ARRAY(SELECT unnest(a.attacl)::text ORDER BY 1), ',')
      FROM pg_attribute a
      JOIN pg_class c ON c.oid = a.attrelid
      JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE n.nspname = 'public' AND a.attnum > 0 AND NOT a.attisdropped
    UNION ALL
    SELECT 'trigger ' || pg_get_triggerdef(t.oid) || ' ' || t.tgenabled::text
      FROM pg_trigger t
      JOIN pg_class c ON c.oid = t.tgrelid
      JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE n.nspname = 'public' AND NOT t.tgisinternal
    UNION ALL
    SELECT 'constraint ' || c.relname || ' ' || k.conname || ' ' || pg_get_constraintdef(k.oid)
      FROM pg_constraint k
      JOIN pg_class c ON c.oid = k.conrelid
      JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE n.nspname = 'public'
    UNION ALL
    SELECT 'index ' || indexdef FROM pg_indexes WHERE schemaname = 'public'
    UNION ALL
    SELECT 'enum ' || t.typname || ' '
           || string_agg(e.enumlabel, ',' ORDER BY e.enumsortorder)
      FROM pg_type t
      JOIN pg_enum e ON e.enumtypid = t.oid
      JOIN pg_namespace n ON n.oid = t.typnamespace
     WHERE n.nspname = 'public'
     GROUP BY t.typname
    UNION ALL
    SELECT 'app role setting ' || unnest(s.setconfig)
      FROM pg_db_role_setting s
      JOIN pg_roles r ON r.oid = s.setrole
      JOIN pg_database d ON d.oid = s.setdatabase
     WHERE r.rolname = 'veriledger_app' AND d.datname = current_database()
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
    # A setting can be set twice, so one left behind would appear on both sides of
    # every comparison below.
    assert not [line for line in schema(admin_engine) if line.startswith("app role setting")]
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


ADD_KEY = text(
    "INSERT INTO api_key (id, client_id, secret_hash, scopes) "
    "VALUES ('0123456789abcdef', 'tests', repeat('a', 64), ARRAY['read'])"
)
ADD_FLAG = text(
    "INSERT INTO reconciliation_anomalies (source, anomaly_score, entry_id, evidence) "
    "VALUES ('MODEL', 0.5, :entry, '{}')"
)


@pytest.mark.parametrize(
    ("table", "revision"),
    [
        ("account", "0002"),
        ("journal_entry", "0003"),
        ("idempotency_key", "0004"),
        ("audit_log", "0007"),
        ("api_key", "0007"),
        ("payment_transaction", "0008"),
        ("outbox_events", "0009"),
        ("reconciliation_anomalies", "0010"),
    ],
)
def test_downgrade_refuses_to_drop_rows_without_opting_in(
    alembic_config: Callable[..., Config],
    rebuild: Callable[..., None],
    admin_engine: Engine,
    app_engine: Engine,
    table: str,
    revision: str,
) -> None:
    """Each table's guard on its own: the schema stops at the revision that owns it, so
    no later table's guard can answer first."""
    rebuild(revision)
    if table == "api_key":
        with admin_engine.begin() as conn:
            conn.execute(ADD_KEY)
    else:
        with app_engine.begin() as conn:
            a, b = open_account(conn, allow_negative=True), open_account(conn, allow_negative=True)
            if table == "journal_entry":
                post(conn, [debit(a, 1), credit(b, 1)])  # an entry without a claim
            if table in ("payment_transaction", "outbox_events"):
                insert_payment(conn)  # from 0009 this also queues an event
            if table == "reconciliation_anomalies":
                entry = post(conn, [debit(a, 1), credit(b, 1)])
                conn.execute(ADD_FLAG, {"entry": entry})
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


def test_a_downgrade_refuses_to_drop_changed_thresholds_but_not_untouched_ones(
    alembic_config: Callable[..., Config], rebuild: Callable[..., None], admin_engine: Engine
) -> None:
    rebuild("0010")
    command.downgrade(alembic_config(), "0009")  # the seeded defaults hold nobody's work
    command.upgrade(alembic_config(), "0010")
    with admin_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE risk_rule_config SET params = '{\"window_seconds\": 60}' "
                "WHERE rule_code = 'DUPLICATE_PAYOUT'"
            )
        )
    head = current_revisions(admin_engine)

    with pytest.raises(RuntimeError, match="risk_rule_config has changed thresholds"):
        command.downgrade(alembic_config(), "0009")

    assert current_revisions(admin_engine) == head
    command.upgrade(alembic_config(), "head")


def test_an_allowed_downgrade_drops_payment_claims_and_keeps_ledger_claims(
    alembic_config: Callable[..., Config],
    rebuild: Callable[..., None],
    admin_engine: Engine,
    app_engine: Engine,
) -> None:
    """The old registry has no room for a payment claim, so removing one is part of
    removing payments. The registry is append-only again afterwards."""
    rebuild("0008")
    with app_engine.begin() as conn:
        a, b = open_account(conn, allow_negative=True), open_account(conn, allow_negative=True)
        payment = insert_payment(conn)
        conn.execute(
            text(
                "INSERT INTO idempotency_key (client_id, key, request_fingerprint, payment_id) "
                "VALUES ('tests', 'payment', repeat('a', 64), :payment)"
            ),
            {"payment": payment},
        )
    service.post_entry(
        app_engine,
        client_id="tests",
        idempotency_key="entry",
        actor="tests",
        description="kept",
        lines=[service.debit(a, inr(1)), service.credit(b, inr(1))],
    )

    command.downgrade(alembic_config("allow_data_loss=true"), "0007")

    with admin_engine.connect() as conn:
        assert conn.execute(text("SELECT key FROM idempotency_key")).scalars().all() == ["entry"]
        with pytest.raises(IntegrityError) as caught:
            conn.execute(text("DELETE FROM idempotency_key"))
    assert constraint_of(caught.value) == "ledger_immutable"
    command.upgrade(alembic_config(), "head")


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


def add_a_flag(conn: Connection) -> None:
    a, b = open_account(conn, allow_negative=True), open_account(conn, allow_negative=True)
    conn.execute(ADD_FLAG, {"entry": post(conn, [debit(a, 1), credit(b, 1)])})


def change_a_threshold(conn: Connection) -> None:
    conn.execute(
        text(
            "UPDATE risk_rule_config SET params = '{\"window_seconds\": 60}' "
            "WHERE rule_code = 'DUPLICATE_PAYOUT'"
        )
    )


@pytest.mark.parametrize(
    ("table", "write", "refusal"),
    [
        ("reconciliation_anomalies", add_a_flag, "reconciliation_anomalies has rows"),
        ("risk_rule_config", change_a_threshold, "risk_rule_config has changed thresholds"),
    ],
)
def test_the_0010_downgrade_sees_a_write_committed_while_it_waits(
    alembic_config: Callable[..., Config],
    rebuild: Callable[..., None],
    admin_engine: Engine,
    table: str,
    write: Callable[[Connection], None],
    refusal: str,
) -> None:
    rebuild("0010")
    waiting = text(
        "SELECT EXISTS (SELECT 1 FROM pg_locks "
        "WHERE relation = CAST(:table AS regclass) AND NOT granted)"
    )

    def downgrade_is_waiting() -> bool:
        with admin_engine.connect() as conn:
            return bool(conn.execute(waiting, {"table": table}).scalar())

    try:
        with ThreadPoolExecutor(max_workers=1) as pool, admin_engine.connect() as writer:
            write(writer)  # not committed yet: invisible to the downgrade's check
            downgrade = pool.submit(command.downgrade, alembic_config(), "0009")
            assert wait_for(downgrade_is_waiting)
            writer.commit()
            with pytest.raises(RuntimeError, match=refusal):
                downgrade.result(timeout=20)
    finally:
        rebuild()  # the write was committed: later tests need the starting thresholds


def settlement_rows(kind: str, admin_engine: Engine, app_engine: Engine) -> None:
    """One kind of row that only revision 0012 can hold."""
    if kind == "settled payment":  # internal, so settled when posted
        with app_engine.begin() as conn:
            payment = new_payment(conn)
            post(conn, payment.lines, payment=payment.id)
            set_state(conn, payment.id, "SETTLED")
        return
    with admin_engine.begin() as conn:
        if kind == "external account":
            open_account(conn, account_type="ASSET", settles_externally=True)
            return
        bank = open_bank(conn)
    if kind == "settlement batch":
        with app_engine.begin() as conn:
            insert_batch(conn, bank, [])


@pytest.mark.parametrize(
    ("kind", "table"),
    [
        ("settlement terms", "settlement_terms"),
        ("settlement batch", "settlement_batch"),
        ("external account", "account"),
        ("settled payment", "payment_transaction"),
    ],
)
def test_the_settlement_downgrade_refuses_to_lose_rows_without_opting_in(
    alembic_config: Callable[..., Config],
    rebuild: Callable[..., None],
    admin_engine: Engine,
    app_engine: Engine,
    kind: str,
    table: str,
) -> None:
    rebuild("0012")
    settlement_rows(kind, admin_engine, app_engine)

    with pytest.raises(RuntimeError, match=f"{table} has rows"):
        command.downgrade(alembic_config(), "0011")

    assert current_revisions(admin_engine) == ["0012"]


def test_an_allowed_settlement_downgrade_keeps_a_settled_payment_as_posted(
    alembic_config: Callable[..., Config],
    rebuild: Callable[..., None],
    admin_engine: Engine,
    app_engine: Engine,
) -> None:
    """The old type has no SETTLED. With the flag, the payment goes back to what M2 called
    a posted payment, and the M2 agreement check still holds for it."""
    rebuild("0012")
    with app_engine.begin() as conn:
        payment = new_payment(conn)
        post(conn, payment.lines, payment=payment.id)
        set_state(conn, payment.id, "SETTLED")

    command.downgrade(alembic_config("allow_data_loss=true"), "0011")

    with admin_engine.begin() as conn:
        state = conn.execute(
            text("SELECT state FROM payment_transaction WHERE id = :id"), {"id": payment.id}
        ).scalar_one()
        conn.execute(text("SELECT payment_check_agreement(:id)"), {"id": payment.id})
    assert state == "AWAITING_SETTLEMENT"
    command.upgrade(alembic_config(), "head")
