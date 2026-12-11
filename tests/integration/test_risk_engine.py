"""Recording what the rules find: once per rule and entry, however often and by however
many workers, with what is needed to explain the flag later."""

from concurrent.futures import ThreadPoolExecutor
from typing import Any
from uuid import UUID

import pytest
import seeding
from ledger_sql import wait_for
from risk_helpers import accounts, at, evaluate
from sqlalchemy import Connection, Engine, event, text
from sqlalchemy.exc import NoResultFound

from veriledger.risk import engine

FLAGS = text(
    "SELECT source, rule_code, rule_version, anomaly_score, entry_id, related_entry_id, "
    "evidence FROM reconciliation_anomalies WHERE entry_id = ANY(:entries) ORDER BY id"
)


def flags(conn: Connection, entries: list[UUID]) -> list[Any]:
    return list(conn.execute(FLAGS, {"entries": entries}))


def committed_flags(app_engine: Engine, entries: list[UUID]) -> list[Any]:
    with app_engine.connect() as conn:
        return flags(conn, entries)


@pytest.fixture
def duplicate(admin_engine: Engine, app_engine: Engine) -> list[UUID]:
    pair = accounts(app_engine)
    payouts = [seeding.Payout(*pair, at(s), amount_minor=500) for s in (0, 300)]
    return seeding.seed(admin_engine, payouts)


def test_a_flag_records_what_raised_it(app_engine: Engine, duplicate: list[UUID]) -> None:
    first, second = duplicate
    with app_engine.begin() as conn:
        assert evaluate(conn, second) == 1
    [flag] = committed_flags(app_engine, duplicate)
    assert (flag.source, flag.rule_code, flag.rule_version, flag.anomaly_score) == (
        "RULE",
        "DUPLICATE_PAYOUT",
        1,
        None,
    )
    assert (flag.entry_id, flag.related_entry_id) == (second, first)
    assert flag.evidence["params"] == {"window_seconds": 600}


def test_evaluating_again_adds_nothing_and_changes_nothing(
    app_engine: Engine, duplicate: list[UUID]
) -> None:
    with app_engine.begin() as conn:
        evaluate(conn, duplicate[1])
    before = committed_flags(app_engine, duplicate)
    for entry in [*duplicate, *duplicate]:  # a redelivery, and the other entry of the pair
        with app_engine.begin() as conn:
            assert evaluate(conn, entry) == 0
    assert committed_flags(app_engine, duplicate) == before


def test_without_the_unique_constraint_a_redelivery_flags_twice(
    admin_conn: Connection, duplicate: list[UUID]
) -> None:
    admin_conn.execute(
        text(
            "ALTER TABLE reconciliation_anomalies "
            "DROP CONSTRAINT uq_reconciliation_anomalies_rule_code"
        )
    )
    assert [evaluate(admin_conn, duplicate[1]) for _ in range(2)] == [1, 1]
    assert len(flags(admin_conn, duplicate)) == 2


WAITING_ON_A_TRANSACTION = text(
    "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'transactionid' AND NOT granted)"
)


def test_two_workers_raising_the_same_flag_at_once_leave_one(
    app_engine: Engine, duplicate: list[UUID]
) -> None:
    def second_worker() -> int:
        with app_engine.begin() as conn:
            return evaluate(conn, duplicate[0])

    def it_waits() -> bool:
        with app_engine.connect() as conn:
            return bool(conn.execute(WAITING_ON_A_TRANSACTION).scalar())

    with ThreadPoolExecutor(max_workers=1) as pool, app_engine.connect() as first:
        assert evaluate(first, duplicate[1]) == 1  # not committed yet
        other = pool.submit(second_worker)
        assert wait_for(it_waits)
        first.commit()
        assert other.result(timeout=20) == 0
    assert len(committed_flags(app_engine, duplicate)) == 1


def test_flags_are_written_in_rule_and_entry_order_however_they_were_found(
    app_engine: Engine, admin_engine: Engine
) -> None:
    """Two workers writing overlapping flags in the same order wait for each other; in
    opposite orders they could deadlock. One statement per rule, not one per flag: in a
    burst a single evaluation can raise thousands."""
    pair = accounts(app_engine)
    entries = seeding.seed(
        admin_engine, [seeding.Payout(*pair, at(60 * n), amount_minor=500) for n in range(8)]
    )
    with app_engine.connect() as conn:
        found = engine.find(conn, entries[0])
    backwards = sorted(found, key=lambda flag: (flag.code, flag.entry_id), reverse=True)
    inserts: list[str] = []

    def count(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        if statement.startswith("INSERT INTO reconciliation_anomalies"):
            inserts.append(statement)

    event.listen(app_engine, "before_cursor_execute", count)
    try:
        with app_engine.begin() as conn:
            assert engine.record(conn, backwards) == len(found) == 11  # 7 repeats, 4 spikes
    finally:
        event.remove(app_engine, "before_cursor_execute", count)
    with app_engine.connect() as conn:
        written = conn.execute(
            text(
                "SELECT rule_code, entry_id FROM reconciliation_anomalies "
                "WHERE entry_id = ANY(:entries) ORDER BY id"
            ),
            {"entries": entries},
        ).all()
    rule_order = list(engine.RULES)
    assert [tuple(row) for row in written] == sorted(
        (tuple(row) for row in written), key=lambda row: (rule_order.index(row[0]), row[1])
    )
    assert len(inserts) == 2


def test_the_thresholds_come_from_the_table(admin_conn: Connection, duplicate: list[UUID]) -> None:
    admin_conn.execute(
        text(
            "UPDATE risk_rule_config SET params = '{\"window_seconds\": 299}' "
            "WHERE rule_code = 'DUPLICATE_PAYOUT'"
        )
    )
    assert evaluate(admin_conn, duplicate[1]) == 0


@pytest.mark.parametrize(
    ("breakage", "error"),
    [
        (
            "UPDATE risk_rule_config SET params = '{}' WHERE rule_code = 'VELOCITY_SPIKE'",
            ValueError,
        ),
        ("DELETE FROM risk_rule_config WHERE rule_code = 'VELOCITY_SPIKE'", NoResultFound),
    ],
    ids=["no thresholds", "no row"],
)
def test_a_missing_threshold_stops_the_evaluation_rather_than_being_guessed(
    admin_conn: Connection, duplicate: list[UUID], breakage: str, error: type[Exception]
) -> None:
    admin_conn.execute(text(breakage))
    with pytest.raises(error):
        evaluate(admin_conn, duplicate[1])
