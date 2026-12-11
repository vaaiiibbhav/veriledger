"""The relay: outbox to Redis, at least once, and again only when a message is lost."""

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest
from delivery_helpers import (
    Submitted,
    assert_posted_once,
    crash,
    event_of,
    sent,
    submit_funded,
    wait_until_unlocked,
    work,
)
from redis import Redis
from redis.exceptions import RedisError
from sqlalchemy import URL, Engine, text

from veriledger.events import __main__ as worker_main
from veriledger.events import relay, streams
from veriledger.events.models import Topic

NOW = timedelta(0)  # any published event counts as old enough to publish again


def event_ids(engine: Engine, submitted: list[Submitted]) -> list[str]:
    return [str(event_of(engine, s.payment_id).id) for s in submitted]


def published_ids(redis: Redis) -> list[str]:
    return [m["event_id"] for m in sent(redis)]


def queue_only(engine: Engine, redis: Redis, submitted: list[Submitted]) -> None:
    """Leave exactly these payments' events unpublished, and their stream empty. The
    funding entries queued events too, and those must not be the ones a test claims."""
    relay.publish_pending(engine, redis, batch=1000)
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE outbox_events SET published_at = NULL WHERE aggregate_id = ANY(:ids)"),
            {"ids": [s.payment_id for s in submitted]},
        )
    redis.delete("vl:txn.accepted")


def test_publishing_sends_only_the_event_id_and_records_it(
    app_engine: Engine, delivery: Redis
) -> None:
    submitted = submit_funded(app_engine)
    assert relay.publish_pending(app_engine, delivery) >= 1
    event = event_of(app_engine, submitted.payment_id)
    assert {"event_id": str(event.id)} in sent(delivery)
    assert (event.published_at is not None, event.publish_count, event.processed_at) == (
        True,
        1,
        None,
    )


def test_a_published_event_is_not_published_again(app_engine: Engine, delivery: Redis) -> None:
    submit_funded(app_engine)
    relay.publish_pending(app_engine, delivery)
    assert relay.publish_pending(app_engine, delivery) == 0


def relay_pausing_in_its_first_xadd(
    engine: Engine, redis: Redis, inside: threading.Event, release: threading.Event
) -> int:
    class PausingRedis:
        def xadd(self, *args: Any, **kwargs: Any) -> Any:
            inside.set()
            assert release.wait(10)
            return redis.xadd(*args, **kwargs)

        def __getattr__(self, name: str) -> Any:
            return getattr(redis, name)

    return relay.publish_pending(engine, PausingRedis(), batch=3)  # type: ignore[arg-type]


def run_two_relays(engine: Engine, redis: Redis) -> list[str]:
    """Relay A claims three events and pauses; relay B then runs to completion."""
    inside, release = threading.Event(), threading.Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(relay_pausing_in_its_first_xadd, engine, redis, inside, release)
        try:
            assert inside.wait(10)
            relay.publish_pending(engine, redis)
        finally:
            release.set()
        first.result(timeout=20)
    return sorted(published_ids(redis))


def test_two_relays_at_once_publish_each_event_once(app_engine: Engine, delivery: Redis) -> None:
    submitted = [submit_funded(app_engine) for _ in range(6)]
    queue_only(app_engine, delivery, submitted)
    assert run_two_relays(app_engine, delivery) == sorted(event_ids(app_engine, submitted))


def test_without_the_row_lock_two_relays_publish_the_same_events(
    app_engine: Engine, delivery: Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    unlocked = text(relay.UNPUBLISHED.text.replace("FOR UPDATE SKIP LOCKED", ""))
    monkeypatch.setattr(relay, "UNPUBLISHED", unlocked)
    submitted = [submit_funded(app_engine) for _ in range(3)]
    queue_only(app_engine, delivery, submitted)
    ids = run_two_relays(app_engine, delivery)
    assert ids == sorted(event_ids(app_engine, submitted) * 2)


def test_a_relay_that_dies_before_committing_publishes_again_with_one_effect(
    app_engine: Engine, delivery: Redis, app_test_url: URL, redis_test_url: str
) -> None:
    submitted = submit_funded(app_engine)
    queue_only(app_engine, delivery, [submitted])
    crash("relay-after-xadd", app_test_url, redis_test_url)
    event = event_of(app_engine, submitted.payment_id)
    wait_until_unlocked(app_engine, event.id)
    assert published_ids(delivery) == [str(event.id)]  # sent, but not recorded
    assert event_of(app_engine, submitted.payment_id).published_at is None

    relay.publish_pending(app_engine, delivery, batch=1000)
    assert published_ids(delivery) == [str(event.id)] * 2
    while work(app_engine, delivery):
        pass
    assert_posted_once(app_engine, submitted)
    assert event_of(app_engine, submitted.payment_id).attempts == 1


def only_the_payment_event(engine: Engine, redis: Redis) -> tuple[Submitted, str]:
    """Publish everything, then forget the funding entries' events."""
    submitted = submit_funded(engine)
    relay.publish_pending(engine, redis, batch=1000)
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE outbox_events SET processed_at = now() WHERE topic = 'risk.evaluate'")
        )
    return submitted, str(event_of(engine, submitted.payment_id).id)


def test_messages_lost_by_redis_are_published_again(app_engine: Engine, delivery: Redis) -> None:
    submitted, _ = only_the_payment_event(app_engine, delivery)
    delivery.flushdb()  # streams and consumer groups are gone

    assert relay.republish_lost(app_engine, delivery, older_than=NOW) == 1
    while work(app_engine, delivery):
        pass
    assert_posted_once(app_engine, submitted)
    assert event_of(app_engine, submitted.payment_id).publish_count == 2


def test_a_consumer_that_is_only_slow_gets_nothing_republished(
    app_engine: Engine, delivery: Redis
) -> None:
    _, event_id = only_the_payment_event(app_engine, delivery)
    for _ in range(3):
        assert relay.republish_lost(app_engine, delivery, older_than=NOW) == 0
    assert published_ids(delivery).count(event_id) == 1


def test_a_waiting_backlog_does_not_hold_back_a_lost_event(
    app_engine: Engine, delivery: Redis
) -> None:
    """New traffic must not keep an event that Redis lost from being sent again."""
    _, lost_id = only_the_payment_event(app_engine, delivery)
    delivery.flushdb()
    newer = submit_funded(app_engine)
    relay.publish_pending(app_engine, delivery, batch=1000)  # nobody reads it yet

    assert relay.republish_lost(app_engine, delivery, older_than=NOW) == 1

    newer_id = str(event_of(app_engine, newer.payment_id).id)
    ids = published_ids(delivery)
    assert (ids.count(lost_id), ids.count(newer_id)) == (1, 1)


def test_a_backlog_too_long_to_list_postpones_republishing(
    app_engine: Engine, delivery: Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(relay, "BACKLOG_LIMIT", 1)
    only_the_payment_event(app_engine, delivery)
    delivery.flushdb()
    for _ in range(2):
        submit_funded(app_engine)
    relay.publish_pending(app_engine, delivery, batch=1000)
    assert relay.republish_lost(app_engine, delivery, older_than=NOW) == 0


def deliver_without_acknowledging(redis: Redis) -> None:
    streams.ensure_group(redis, Topic.TXN_ACCEPTED)
    redis.xreadgroup("cg:posting", "gone", {"vl:txn.accepted": ">"}, count=1000)


def test_a_delivered_but_unacknowledged_message_is_not_sent_again(
    app_engine: Engine, delivery: Redis
) -> None:
    """It is not lost: it stays pending until a consumer reclaims it. A second copy
    would use up an attempt without waiting for the reclaim delay."""
    _, event_id = only_the_payment_event(app_engine, delivery)
    deliver_without_acknowledging(delivery)
    for _ in range(3):
        assert relay.republish_lost(app_engine, delivery, older_than=NOW) == 0
    assert published_ids(delivery).count(event_id) == 1


def test_a_pending_message_that_was_trimmed_away_is_sent_again(
    app_engine: Engine, delivery: Redis
) -> None:
    submitted, event_id = only_the_payment_event(app_engine, delivery)
    deliver_without_acknowledging(delivery)
    delivery.xtrim("vl:txn.accepted", maxlen=0, approximate=False)
    assert relay.republish_lost(app_engine, delivery, older_than=NOW) == 1
    assert published_ids(delivery) == [event_id]
    while work(app_engine, delivery):
        pass
    assert_posted_once(app_engine, submitted)


@pytest.mark.parametrize(
    "value", ["9" * 5000, b"\xff\xfe"], ids=["thousands of digits", "not utf-8"]
)
def test_a_hostile_message_does_not_stop_the_relay(
    app_engine: Engine, delivery: Redis, value: str | bytes
) -> None:
    only_the_payment_event(app_engine, delivery)
    delivery.xadd("vl:risk.evaluate", {"event_id": value})
    delivery.delete("vl:txn.accepted")
    assert relay.republish_lost(app_engine, delivery, older_than=NOW) == 1


def test_the_relay_process_sends_lost_events_again(
    app_engine: Engine, delivery: Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`republish_lost` only helps if the running relay calls it."""
    _, event_id = only_the_payment_event(app_engine, delivery)
    delivery.flushdb()
    monkeypatch.setattr(worker_main, "REDRIVE_AFTER", NOW)
    worker_main.relay_steps(app_engine, delivery)()
    assert published_ids(delivery).count(event_id) == 1


def test_a_recently_published_event_is_left_alone(app_engine: Engine, delivery: Redis) -> None:
    only_the_payment_event(app_engine, delivery)
    delivery.flushdb()
    assert relay.republish_lost(app_engine, delivery, older_than=timedelta(hours=1)) == 0


def test_while_redis_is_unreachable_events_wait(app_engine: Engine, delivery: Redis) -> None:
    submitted = submit_funded(app_engine)
    unreachable = streams.connect("redis://127.0.0.1:1/15")
    with pytest.raises(RedisError):
        relay.publish_pending(app_engine, unreachable)
    assert event_of(app_engine, submitted.payment_id).published_at is None


def test_closed_events_are_never_published(app_engine: Engine, delivery: Redis) -> None:
    submitted = submit_funded(app_engine)
    closed: UUID = submitted.payment_id
    with app_engine.begin() as conn:
        conn.execute(
            text("UPDATE outbox_events SET dead_lettered_at = now() WHERE aggregate_id = :id"),
            {"id": closed},
        )
    relay.publish_pending(app_engine, delivery, batch=1000)
    assert str(event_of(app_engine, closed).id) not in published_ids(delivery)
