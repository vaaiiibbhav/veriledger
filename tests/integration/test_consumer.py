"""The consumers: exactly once in effect, bounded retries and a dead-letter stream."""

import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from uuid import UUID

import pytest
from delivery_helpers import (
    Submitted,
    assert_posted_once,
    crash,
    entries_for,
    event_of,
    pending,
    sent,
    state_of,
    submit_funded,
    wait_until_unlocked,
    work,
)
from ledger_sql import inr, insert_payment, wait_for
from redis import Redis
from sqlalchemy import URL, Connection, Engine, make_url, text
from sqlalchemy.exc import OperationalError

from veriledger.db import make_engine
from veriledger.events import consumer, posting, relay, streams
from veriledger.events.models import Topic
from veriledger.events.posting import POSTING
from veriledger.ledger import errors, service

STREAM = "vl:txn.accepted"


def publish(engine: Engine, redis: Redis, submitted: Submitted) -> str:
    """Put only this payment's event on its stream and return the event id."""
    event_id = str(event_of(engine, submitted.payment_id).id)
    streams.ensure_group(redis, Topic.TXN_ACCEPTED)
    redis.xadd(STREAM, {"event_id": event_id})
    return event_id


@pytest.fixture
def queued(app_engine: Engine, delivery: Redis) -> Submitted:
    submitted = submit_funded(app_engine)
    publish(app_engine, delivery, submitted)
    return submitted


def test_a_delivery_posts_the_payment_and_removes_the_message(
    app_engine: Engine, delivery: Redis, queued: Submitted
) -> None:
    assert work(app_engine, delivery) == 1
    assert_posted_once(app_engine, queued)
    assert service.balance(app_engine, queued.wallet) == inr(60)
    event = event_of(app_engine, queued.payment_id)
    assert (event.processed_at is not None, event.attempts) == (True, 1)
    assert (pending(delivery), sent(delivery)) == (0, [])


def test_the_posting_is_attributed_to_the_requester_and_logged_as_the_worker(
    app_engine: Engine, delivery: Redis, queued: Submitted
) -> None:
    work(app_engine, delivery)
    with app_engine.connect() as conn:
        entry = conn.execute(
            text("SELECT id, actor FROM journal_entry WHERE transaction_id = :id"),
            {"id": queued.payment_id},
        ).one()
        logged = conn.execute(
            text("SELECT actor FROM audit_log WHERE row_id = :id AND table_name = 'journal_entry'"),
            {"id": str(entry.id)},
        ).scalar_one()
    assert (entry.actor, logged) == ("tests", "system:posting")


# --- redelivery ----------------------------------------------------------------------


def test_the_same_event_delivered_again_changes_nothing(
    app_engine: Engine, delivery: Redis, queued: Submitted
) -> None:
    work(app_engine, delivery)
    publish(app_engine, delivery, queued)  # a new stream id for the same event
    assert work(app_engine, delivery) == 1
    assert_posted_once(app_engine, queued)
    assert (pending(delivery), event_of(app_engine, queued.payment_id).attempts) == (0, 1)


def recording(calls: list[UUID]) -> consumer.Subscription:
    """A handler with no guard of its own."""

    def record(_: Connection, aggregate_id: UUID) -> None:
        calls.append(aggregate_id)

    return consumer.Subscription(topic=Topic.TXN_ACCEPTED, handle=record)


def test_a_processed_event_never_reaches_the_handler_again(
    app_engine: Engine, delivery: Redis, queued: Submitted
) -> None:
    calls: list[UUID] = []
    work(app_engine, delivery, recording(calls))
    publish(app_engine, delivery, queued)
    work(app_engine, delivery, recording(calls))
    assert calls == [queued.payment_id]


def test_without_the_processed_marker_the_handler_runs_again(
    app_engine: Engine, delivery: Redis, queued: Submitted
) -> None:
    calls: list[UUID] = []
    work(app_engine, delivery, recording(calls))
    with app_engine.begin() as conn:
        conn.execute(
            text("UPDATE outbox_events SET processed_at = NULL WHERE aggregate_id = :id"),
            {"id": queued.payment_id},
        )
    publish(app_engine, delivery, queued)
    work(app_engine, delivery, recording(calls))
    assert calls == [queued.payment_id, queued.payment_id]


def post_twice(engine: Engine, payment_id: UUID) -> None:
    """Call the handler twice, past the consumer's own check."""
    for _ in range(2):
        with service.domain_errors(), engine.begin() as conn:
            posting.post_payment(conn, payment_id)


def test_a_payment_that_has_left_accepted_is_not_posted_again(
    app_engine: Engine, delivery: Redis
) -> None:
    submitted = submit_funded(app_engine)
    post_twice(app_engine, submitted.payment_id)
    assert_posted_once(app_engine, submitted)


def test_without_the_state_condition_a_redelivery_is_an_error(
    app_engine: Engine, delivery: Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The database still refuses the second change, so the money stays right, but a
    harmless redelivery would now burn attempts and be dead-lettered."""
    unconditional = text(posting.START_POSTING.text.replace("AND state = 'ACCEPTED'", ""))
    monkeypatch.setattr(posting, "START_POSTING", unconditional)
    submitted = submit_funded(app_engine)
    with pytest.raises(errors.IllegalPaymentTransitionError):
        post_twice(app_engine, submitted.payment_id)
    assert_posted_once(app_engine, submitted)


# The third layer, one original entry per payment, is shown with and without its index
# in test_payment_rules.py.


def post_slowly(inside: threading.Event, release: threading.Event) -> consumer.Subscription:
    def slow(conn: Connection, payment_id: UUID) -> None:
        posting.post_payment(conn, payment_id)
        inside.set()
        assert release.wait(10)

    return replace(POSTING, handle=slow)


def someone_waits_for_a_lock(admin_engine: Engine) -> bool:
    query = text(
        "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
        "WHERE datname = current_database() AND wait_event_type = 'Lock')"
    )
    with admin_engine.connect() as conn:
        return bool(conn.execute(query).scalar_one())


def test_two_workers_on_one_event_post_it_once(
    app_engine: Engine, admin_engine: Engine, delivery: Redis, queued: Submitted
) -> None:
    publish(app_engine, delivery, queued)  # a duplicate for the second worker
    inside, release = threading.Event(), threading.Event()

    def run(name: str, subscription: consumer.Subscription) -> int:
        return consumer.consume_once(
            app_engine,
            delivery,
            subscription,
            consumer=name,
            block_ms=100,
            reclaim_idle_ms=60_000,  # neither takes the other's message
            batch=1,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(run, "worker-1", post_slowly(inside, release))
        try:
            assert inside.wait(10)
            second = pool.submit(run, "worker-2", POSTING)
            assert wait_for(lambda: someone_waits_for_a_lock(admin_engine))
        finally:
            release.set()
        assert (first.result(timeout=20), second.result(timeout=20)) == (1, 1)
    assert_posted_once(app_engine, queued)
    assert (pending(delivery), event_of(app_engine, queued.payment_id).attempts) == (0, 1)


def test_a_worker_that_dies_before_acking_leaves_one_posting(
    app_engine: Engine,
    delivery: Redis,
    queued: Submitted,
    app_test_url: URL,
    redis_test_url: str,
) -> None:
    crash("worker-before-ack", app_test_url, redis_test_url)
    assert_posted_once(app_engine, queued)  # committed before it died
    assert pending(delivery) == 1

    assert work(app_engine, delivery) == 1  # another worker reclaims the message
    assert_posted_once(app_engine, queued)
    assert (pending(delivery), sent(delivery)) == (0, [])


# --- failures ------------------------------------------------------------------------


def broken(_: Connection, __: UUID) -> None:
    raise RuntimeError("the handler is broken")


def dead_letters(redis: Redis) -> list[dict[str, str]]:
    return sent(redis, streams.DEAD_LETTERS)


def test_a_failing_event_is_retried_then_dead_lettered(
    app_engine: Engine, delivery: Redis, queued: Submitted
) -> None:
    failing = replace(POSTING, handle=broken)
    for attempt in range(1, consumer.MAX_ATTEMPTS):
        work(app_engine, delivery, failing)
        event = event_of(app_engine, queued.payment_id)
        assert (event.attempts, event.dead_lettered_at, pending(delivery)) == (attempt, None, 1)
        assert "the handler is broken" in event.last_error
    assert dead_letters(delivery) == []
    assert state_of(app_engine, queued.payment_id) == ("ACCEPTED", None)

    work(app_engine, delivery, failing)

    [letter] = dead_letters(delivery)
    assert (letter["topic"], letter["attempts"]) == ("txn.accepted", "5")
    assert letter["aggregate_id"] == str(queued.payment_id)
    assert "Traceback" in letter["error"]
    assert "the handler is broken" in letter["error"]
    assert event_of(app_engine, queued.payment_id).dead_lettered_at is not None
    assert state_of(app_engine, queued.payment_id) == ("FAILED", "PROCESSING_FAILED")
    assert entries_for(app_engine, queued.payment_id) == 0
    assert (pending(delivery), work(app_engine, delivery, failing)) == (0, 0)


def test_a_handler_that_kills_its_process_also_reaches_the_limit(
    app_engine: Engine,
    delivery: Redis,
    queued: Submitted,
    app_test_url: URL,
    redis_test_url: str,
) -> None:
    for _ in range(consumer.MAX_ATTEMPTS):
        crash("worker-in-handler", app_test_url, redis_test_url)
        wait_until_unlocked(app_engine, event_of(app_engine, queued.payment_id).id)
    calls: list[UUID] = []
    survivor = replace(recording(calls), on_dead_letter=posting.fail_payment)

    work(app_engine, delivery, survivor)

    assert calls == []  # dead-lettered without running the handler again
    [letter] = dead_letters(delivery)
    assert "did not finish" in letter["error"]
    assert state_of(app_engine, queued.payment_id) == ("FAILED", "PROCESSING_FAILED")
    assert pending(delivery) == 0


def test_a_new_duplicate_cannot_cut_off_an_attempt_that_may_be_running(
    app_engine: Engine, delivery: Redis, queued: Submitted
) -> None:
    """Another worker has counted the last attempt and not yet locked the event."""
    with app_engine.begin() as conn:
        conn.execute(
            text("UPDATE outbox_events SET attempts = :count WHERE aggregate_id = :id"),
            {"count": consumer.MAX_ATTEMPTS, "id": queued.payment_id},
        )
    taken = consumer.consume_once(
        app_engine,
        delivery,
        POSTING,
        consumer="worker-2",
        block_ms=100,
        reclaim_idle_ms=60_000,  # reads the duplicate as a new message
    )
    assert taken == 1
    assert dead_letters(delivery) == []
    assert state_of(app_engine, queued.payment_id) == ("ACCEPTED", None)
    assert pending(delivery) == 1

    work(app_engine, delivery)  # nobody finished it, so the reclaimed message ends it
    assert len(dead_letters(delivery)) == 1
    assert state_of(app_engine, queued.payment_id) == ("FAILED", "PROCESSING_FAILED")
    assert pending(delivery) == 0


def test_a_dead_letter_changes_nothing_unless_its_consumer_says_so(
    app_engine: Engine, delivery: Redis, queued: Submitted
) -> None:
    """Only the posting consumer fails payments. Another consumer's dead letter, such
    as a risk check, leaves them alone."""
    failing = consumer.Subscription(topic=Topic.TXN_ACCEPTED, handle=broken)
    for _ in range(consumer.MAX_ATTEMPTS):
        work(app_engine, delivery, failing)
    assert len(dead_letters(delivery)) == 1
    assert state_of(app_engine, queued.payment_id) == ("ACCEPTED", None)


def test_a_dead_letter_never_changes_a_payment_that_has_posted(
    app_engine: Engine, delivery: Redis, queued: Submitted
) -> None:
    """The payment posted by another route while its event stayed open."""
    with service.domain_errors(), app_engine.begin() as conn:
        posting.post_payment(conn, queued.payment_id)
    failing = replace(POSTING, handle=broken)
    for _ in range(consumer.MAX_ATTEMPTS):
        work(app_engine, delivery, failing)
    assert_posted_once(app_engine, queued)
    assert event_of(app_engine, queued.payment_id).dead_lettered_at is not None
    assert (len(dead_letters(delivery)), pending(delivery)) == (1, 0)


@pytest.mark.parametrize("outcome", ["AWAITING_SETTLEMENT", "REJECTED", "FAILED"])
def test_every_state_change_is_logged_with_who_made_it(
    app_engine: Engine, delivery: Redis, outcome: str
) -> None:
    submitted = submit_funded(app_engine, amount=101 if outcome == "REJECTED" else 40)
    publish(app_engine, delivery, submitted)
    failing = replace(POSTING, handle=broken) if outcome == "FAILED" else POSTING
    while work(app_engine, delivery, failing):
        pass
    with app_engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT db_role, actor, before ->> 'state' AS was, after ->> 'state' AS became "
                "FROM audit_log WHERE table_name = 'payment_transaction' AND row_id = :id "
                "ORDER BY id"
            ),
            {"id": str(submitted.payment_id)},
        ).all()
    assert [tuple(row) for row in rows] == [
        ("veriledger_app", "tests", None, "ACCEPTED"),
        ("veriledger_app", "system:posting", "ACCEPTED", outcome),
    ]


def leak_a_row_in_an_error(conn: Connection, _: UUID) -> None:
    insert_payment(conn, amount_minor=0, description="MARKER-IN-A-FAILING-ROW")


def test_dead_letters_quote_no_row_values(
    app_engine: Engine, delivery: Redis, queued: Submitted
) -> None:
    """PostgreSQL quotes the failing row in a constraint error. It stays out."""
    failing = replace(POSTING, handle=leak_a_row_in_an_error)
    for _ in range(consumer.MAX_ATTEMPTS):
        work(app_engine, delivery, failing)
    [letter] = dead_letters(delivery)
    assert "ck_payment_transaction_amount_positive" in letter["error"]
    assert "MARKER" not in letter["error"]
    assert "MARKER" not in event_of(app_engine, queued.payment_id).last_error


def test_without_enough_funds_the_payment_is_rejected_at_once(
    app_engine: Engine, delivery: Redis
) -> None:
    submitted = submit_funded(app_engine, amount=101, balance=100)
    publish(app_engine, delivery, submitted)
    work(app_engine, delivery)
    assert state_of(app_engine, submitted.payment_id) == ("REJECTED", "INSUFFICIENT_FUNDS")
    assert entries_for(app_engine, submitted.payment_id) == 0
    assert service.balance(app_engine, submitted.wallet) == inr(100)
    event = event_of(app_engine, submitted.payment_id)
    assert (event.processed_at is not None, event.attempts) == (True, 1)
    assert (pending(delivery), dead_letters(delivery)) == (0, [])


@pytest.mark.parametrize(
    "fields",
    [{"event_id": "999999999"}, {"event_id": "not-a-number"}, {"event_id": "-1"}, {"x": "1"}],
    ids=["unknown id", "not a number", "negative", "no id"],
)
def test_a_message_that_names_no_event_is_dropped(
    app_engine: Engine, delivery: Redis, fields: dict[str, str]
) -> None:
    streams.ensure_group(delivery, Topic.TXN_ACCEPTED)
    delivery.xadd(STREAM, fields)  # type: ignore[arg-type]
    assert work(app_engine, delivery) == 1
    assert (pending(delivery), sent(delivery), dead_letters(delivery)) == (0, [], [])


def test_a_message_on_the_wrong_stream_is_dropped(app_engine: Engine, delivery: Redis) -> None:
    submitted = submit_funded(app_engine)
    event_id = event_of(app_engine, submitted.payment_id).id
    risk = consumer.Subscription(topic=Topic.RISK_EVALUATE, handle=broken)
    streams.ensure_group(delivery, Topic.RISK_EVALUATE)
    delivery.xadd("vl:risk.evaluate", {"event_id": str(event_id)})
    work(app_engine, delivery, risk)
    assert event_of(app_engine, submitted.payment_id).attempts == 0
    assert pending(delivery, Topic.RISK_EVALUATE) == 0


def test_a_database_outage_counts_no_attempts(
    app_engine: Engine, delivery: Redis, queued: Submitted
) -> None:
    down = make_engine(make_url("postgresql+psycopg://nobody:x@127.0.0.1:1/none"))
    with pytest.raises(OperationalError):
        work(down, delivery)
    assert (pending(delivery), event_of(app_engine, queued.payment_id).attempts) == (1, 0)
    work(app_engine, delivery)
    assert_posted_once(app_engine, queued)


def test_the_relay_and_the_worker_together(app_engine: Engine, delivery: Redis) -> None:
    submitted = submit_funded(app_engine)
    relay.publish_pending(app_engine, delivery, batch=1000)
    while work(app_engine, delivery):
        pass
    assert_posted_once(app_engine, submitted)
