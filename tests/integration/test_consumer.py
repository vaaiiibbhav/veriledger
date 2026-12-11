"""The consumers: exactly once in effect, bounded retries and a dead-letter stream."""

import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Any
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
from ledger_sql import inr, insert_payment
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


def take(
    engine: Engine,
    redis: Redis,
    name: str,
    subscription: consumer.Subscription = POSTING,
    *,
    reclaim_idle_ms: int = 60_000,  # by default, only new messages
    batch: int = 1,
) -> int:
    return consumer.consume_once(
        engine,
        redis,
        subscription,
        consumer=name,
        block_ms=100,
        reclaim_idle_ms=reclaim_idle_ms,
        batch=batch,
    )


def test_two_workers_on_one_event_post_it_once(
    app_engine: Engine, delivery: Redis, queued: Submitted
) -> None:
    publish(app_engine, delivery, queued)  # a duplicate for the second worker
    inside, release = threading.Event(), threading.Event()
    slowly = post_slowly(inside, release)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(take, app_engine, delivery, "worker-1", slowly)
        try:
            assert inside.wait(10)
            assert take(app_engine, delivery, "worker-2") == 1  # returns at once
            assert pending(delivery) == 2  # and leaves its message unacknowledged
        finally:
            release.set()
        assert first.result(timeout=20) == 1
    work(app_engine, delivery)  # the duplicate comes back and finds nothing to do
    assert_posted_once(app_engine, queued)
    assert (pending(delivery), event_of(app_engine, queued.payment_id).attempts) == (0, 1)


def set_attempts(engine: Engine, payment_id: UUID, count: int) -> None:
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE outbox_events SET attempts = :count WHERE aggregate_id = :id"),
            {"count": count, "id": payment_id},
        )


def meet_the_last_attempt_in_its_gap(
    engine: Engine,
    redis: Redis,
    queued: Submitted,
    monkeypatch: pytest.MonkeyPatch,
    duplicate: str,
) -> None:
    """Worker 1 has counted the last attempt and has not yet locked the event. Worker 2
    now gets another message for the same event."""
    set_attempts(engine, queued.payment_id, consumer.MAX_ATTEMPTS - 1)
    publish(engine, redis, queued)  # the second message
    if duplicate == "left pending":  # delivered earlier to a worker that went away
        redis.xreadgroup("cg:posting", "gone", {STREAM: ">"}, count=1)
    inside, release = threading.Event(), threading.Event()
    handle = consumer._handle

    def pause_first(*args: Any) -> None:
        if not inside.is_set():
            inside.set()
            assert release.wait(10)
        handle(*args)

    monkeypatch.setattr(consumer, "_handle", pause_first)
    idle = 0 if duplicate == "left pending" else 60_000  # 0 reclaims every pending one
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(take, engine, redis, "worker-1")
        try:
            assert inside.wait(10)
            take(engine, redis, "worker-2", reclaim_idle_ms=idle, batch=10)
        finally:
            release.set()
        first.result(timeout=20)


@pytest.mark.parametrize("duplicate", ["new", "left pending"])
def test_a_duplicate_cannot_cut_off_an_attempt_that_is_under_way(
    app_engine: Engine,
    delivery: Redis,
    queued: Submitted,
    monkeypatch: pytest.MonkeyPatch,
    duplicate: str,
) -> None:
    meet_the_last_attempt_in_its_gap(app_engine, delivery, queued, monkeypatch, duplicate)
    assert dead_letters(delivery) == []
    assert_posted_once(app_engine, queued)
    work(app_engine, delivery)
    assert pending(delivery) == 0


@pytest.mark.parametrize("duplicate", ["new", "left pending"])
def test_without_the_event_lock_a_duplicate_fails_a_payment_that_would_have_posted(
    app_engine: Engine,
    delivery: Redis,
    queued: Submitted,
    monkeypatch: pytest.MonkeyPatch,
    duplicate: str,
) -> None:
    monkeypatch.setattr(consumer, "TAKE_EVENT", text("SELECT CAST(:id AS bigint) > 0"))
    meet_the_last_attempt_in_its_gap(app_engine, delivery, queued, monkeypatch, duplicate)
    assert state_of(app_engine, queued.payment_id) == ("FAILED", "PROCESSING_FAILED")
    assert len(dead_letters(delivery)) == 1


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


HOSTILE: dict[str, dict[Any, Any]] = {
    "unknown id": {"event_id": "999999999"},
    "not a number": {"event_id": "not-a-number"},
    "negative": {"event_id": "-1"},
    "no id": {"x": "1"},
    "past bigint": {"event_id": "9" * 19},
    "thousands of digits": {"event_id": "9" * 5000},  # int() itself refuses this
    "id that is not utf-8": {"event_id": b"\xff\xfe"},
    "field that is not utf-8": {b"\xff\xfe": b"1"},
}


@pytest.mark.parametrize("fields", HOSTILE.values(), ids=HOSTILE.keys())
def test_a_message_that_names_no_event_is_dropped(
    app_engine: Engine, delivery: Redis, fields: dict[Any, Any]
) -> None:
    submitted = submit_funded(app_engine)
    streams.ensure_group(delivery, Topic.TXN_ACCEPTED)
    delivery.xadd(STREAM, fields)
    publish(app_engine, delivery, submitted)  # an honest message behind it
    assert work(app_engine, delivery) == 2
    assert_posted_once(app_engine, submitted)
    assert (pending(delivery), sent(delivery), dead_letters(delivery)) == (0, [], [])


def test_a_worker_that_dies_after_sending_a_dead_letter_loses_nothing(
    app_engine: Engine,
    delivery: Redis,
    queued: Submitted,
    app_test_url: URL,
    redis_test_url: str,
) -> None:
    """The dead letter is sent before the commit that records it. A crash in between
    repeats it later. Sent after the commit, it could be lost."""
    set_attempts(app_engine, queued.payment_id, consumer.MAX_ATTEMPTS - 1)
    crash("worker-after-dead-letter", app_test_url, redis_test_url)
    wait_until_unlocked(app_engine, event_of(app_engine, queued.payment_id).id)
    assert len(dead_letters(delivery)) == 1
    assert event_of(app_engine, queued.payment_id).dead_lettered_at is None
    assert state_of(app_engine, queued.payment_id) == ("ACCEPTED", None)

    work(app_engine, delivery)

    assert len(dead_letters(delivery)) == 2
    assert event_of(app_engine, queued.payment_id).dead_lettered_at is not None
    assert state_of(app_engine, queued.payment_id) == ("FAILED", "PROCESSING_FAILED")


def test_a_rejection_does_nothing_if_the_event_was_closed_meanwhile(
    app_engine: Engine, delivery: Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rejection is recorded in a second transaction. Here the event is closed
    between the two, at the point where the consumer logs the rejection."""
    submitted = submit_funded(app_engine, amount=101, balance=100)
    publish(app_engine, delivery, submitted)
    log_info = consumer.log.info

    def close_then_log(message: str, *args: object) -> None:
        if "was rejected" in message:
            with app_engine.begin() as conn:
                conn.execute(
                    text("UPDATE outbox_events SET processed_at = now() WHERE aggregate_id = :id"),
                    {"id": submitted.payment_id},
                )
        log_info(message, *args)

    monkeypatch.setattr(consumer.log, "info", close_then_log)
    work(app_engine, delivery)
    assert state_of(app_engine, submitted.payment_id) == ("ACCEPTED", None)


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
