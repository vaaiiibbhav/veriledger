"""The outbox: the database writes one event, in the same transaction, for every new
payment and journal entry, whoever writes them."""

from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from ledger_sql import (
    constraint_of,
    credit,
    debit,
    funded_wallet,
    mirrored,
    new_payment,
    open_account,
    post,
)
from sqlalchemy import Connection, Engine, Row, text
from sqlalchemy.exc import IntegrityError, ProgrammingError

EVENTS = text(
    "SELECT topic, published_at, publish_count, attempts, processed_at, dead_lettered_at "
    "FROM outbox_events WHERE aggregate_id = :id"
)


def events_for(conn: Connection, aggregate_id: UUID) -> list[Row[Any]]:
    return list(conn.execute(EVENTS, {"id": aggregate_id}))


def new_entry(conn: Connection) -> UUID:
    a, b = open_account(conn, allow_negative=True), open_account(conn, allow_negative=True)
    return post(conn, [debit(a, 1), credit(b, 1)])


@pytest.mark.parametrize(
    ("kind", "topic"), [("payment", "txn.accepted"), ("entry", "risk.evaluate")]
)
def test_a_new_row_queues_exactly_one_event(app_engine: Engine, kind: str, topic: str) -> None:
    with app_engine.begin() as conn:
        created = new_payment(conn).id if kind == "payment" else new_entry(conn)
    with app_engine.connect() as conn:
        [event] = events_for(conn, created)
    assert tuple(event) == (topic, None, 0, 0, None, None)


def test_an_event_holds_a_topic_ids_and_delivery_state_and_no_payload(app_engine: Engine) -> None:
    """A consumer reads the facts from the tables that own them, so those tables can
    change without breaking events that are already queued."""
    with app_engine.connect() as conn:
        columns = set(
            conn.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name = 'outbox_events'"
                )
            ).scalars()
        )
    identity = {"id", "topic", "aggregate_id", "created_at"}
    delivery_state = {
        "published_at",
        "publish_count",
        "attempts",
        "processed_at",
        "dead_lettered_at",
        "last_error",
    }
    assert columns == identity | delivery_state


def test_a_reversal_queues_its_own_event(app_engine: Engine) -> None:
    with app_engine.begin() as conn:
        a, b = open_account(conn, allow_negative=True), open_account(conn, allow_negative=True)
        lines = [debit(a, 1), credit(b, 1)]
        original = post(conn, lines)
    with app_engine.begin() as conn:
        reversal = post(conn, mirrored(lines), reverses=original)
    with app_engine.connect() as conn:
        assert [e.topic for e in events_for(conn, reversal)] == ["risk.evaluate"]


def test_a_posting_refused_at_commit_leaves_no_event(app_engine: Engine) -> None:
    with app_engine.begin() as conn:
        wallet, _ = funded_wallet(conn, 10)
        sink = open_account(conn)
    with pytest.raises(IntegrityError), app_engine.begin() as conn:
        refused = post(conn, [debit(wallet, 11), credit(sink, 11)])
    with app_engine.connect() as conn:
        assert events_for(conn, refused) == []


@pytest.mark.parametrize(
    ("trigger", "table", "kind"),
    [
        ("journal_entry_outbox", "journal_entry", "entry"),
        ("payment_transaction_outbox", "payment_transaction", "payment"),
    ],
)
def test_without_the_trigger_a_new_row_queues_nothing(
    admin_conn: Connection, trigger: str, table: str, kind: str
) -> None:
    admin_conn.execute(text(f"DROP TRIGGER {trigger} ON {table}"))
    created = new_payment(admin_conn).id if kind == "payment" else new_entry(admin_conn)
    assert events_for(admin_conn, created) == []


INSERT_EVENT = text("INSERT INTO outbox_events (topic, aggregate_id) VALUES (:topic, :id)")


@pytest.fixture
def queued(app_engine: Engine) -> UUID:
    with app_engine.begin() as conn:
        return new_entry(conn)


def test_there_is_one_event_per_topic_and_row(admin_conn: Connection, queued: UUID) -> None:
    with pytest.raises(IntegrityError) as caught:
        admin_conn.execute(INSERT_EVENT, {"topic": "risk.evaluate", "id": queued})
    assert constraint_of(caught.value) == "uq_outbox_events_topic"


def test_without_the_unique_constraint_an_event_is_queued_twice(
    admin_conn: Connection, queued: UUID
) -> None:
    admin_conn.execute(text("ALTER TABLE outbox_events DROP CONSTRAINT uq_outbox_events_topic"))
    admin_conn.execute(INSERT_EVENT, {"topic": "risk.evaluate", "id": queued})
    assert len(events_for(admin_conn, queued)) == 2


@pytest.mark.parametrize(
    ("statement", "constraint"),
    [
        (
            "INSERT INTO outbox_events (topic, aggregate_id) VALUES ('made.up', :id)",
            "ck_outbox_events_topic_known",
        ),
        (
            "UPDATE outbox_events SET processed_at = now(), dead_lettered_at = now() "
            "WHERE aggregate_id = :id",
            "ck_outbox_events_closed_once",
        ),
    ],
)
def test_an_event_has_a_known_topic_and_closes_only_one_way(
    admin_conn: Connection, queued: UUID, statement: str, constraint: str
) -> None:
    with pytest.raises(IntegrityError) as caught:
        admin_conn.execute(text(statement), {"id": queued})
    assert constraint_of(caught.value) == constraint


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO outbox_events (topic, aggregate_id) VALUES ('txn.accepted', :id)",
        "DELETE FROM outbox_events WHERE aggregate_id = :id",
        "UPDATE outbox_events SET aggregate_id = gen_random_uuid() WHERE aggregate_id = :id",
        "UPDATE outbox_events SET topic = 'txn.accepted' WHERE aggregate_id = :id",
    ],
)
def test_the_app_role_cannot_add_remove_or_rewrite_events(
    app_engine: Engine, statement: str
) -> None:
    with app_engine.connect() as conn, pytest.raises(ProgrammingError) as caught:
        conn.execute(text(statement), {"id": uuid4()})
    assert isinstance(caught.value.orig, psycopg.errors.InsufficientPrivilege)


def test_the_app_role_can_claim_unpublished_events_and_mark_them(
    app_engine: Engine, queued: UUID
) -> None:
    """`FOR UPDATE SKIP LOCKED` needs UPDATE on at least one column."""
    with app_engine.begin() as conn:
        claimed = conn.execute(
            text(
                "SELECT id FROM outbox_events WHERE aggregate_id = :id AND published_at IS NULL "
                "FOR UPDATE SKIP LOCKED"
            ),
            {"id": queued},
        ).scalar_one()
        conn.execute(
            text(
                "UPDATE outbox_events SET published_at = now(), publish_count = publish_count + 1 "
                "WHERE id = :id"
            ),
            {"id": claimed},
        )
