"""Two sessions working on one bank account's settlement, interleaved deterministically.

The lock only matters across sessions, so its "breaks without it" test commits a copy
of the lock function that takes no lock, and restores the original in `finally`.
"""

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date
from uuid import UUID

import pytest
from ledger_sql import (
    constraint_of,
    credit,
    debit,
    open_account,
    post,
    run_checks_now,
    wait_for,
)
from settlement_sql import Bank, awaiting, india_today, row_for, settlement_file
from sqlalchemy import Engine, text
from sqlalchemy.exc import IntegrityError

from veriledger.ledger import service
from veriledger.ledger.service import domain_errors
from veriledger.reconciliation.service import import_batch, reconcile

LOCK_DEFINITION = text("SELECT pg_get_functiondef('settlement_lock_account(uuid)'::regprocedure)")
THE_LOCK = " FOR NO KEY UPDATE;"


@contextmanager
def lock_function_without_the_lock(admin_engine: Engine) -> Iterator[None]:
    with admin_engine.begin() as conn:
        original: str = conn.execute(LOCK_DEFINITION).scalar_one()
        assert original.count(THE_LOCK) == 1
        weakened = original.replace(THE_LOCK, ";")
        conn.execution_options(no_parameters=True).exec_driver_sql(weakened)
    try:
        yield
    finally:
        with admin_engine.begin() as conn:
            conn.execution_options(no_parameters=True).exec_driver_sql(original)
            assert conn.execute(LOCK_DEFINITION).scalar_one() == original


def wait_until_blocked(admin_engine: Engine, pid: int) -> bool:
    query = text("SELECT wait_event_type FROM pg_stat_activity WHERE pid = :pid")

    def waiting() -> bool:
        with admin_engine.connect() as conn:
            return bool(conn.execute(query, {"pid": pid}).scalar() == "Lock")

    return wait_for(waiting)


def one_line_batch(app_engine: Engine, bank: Bank) -> UUID:
    with app_engine.begin() as conn:
        payment = awaiting(conn, bank)
        today: date = india_today(conn)
    return import_batch(
        app_engine,
        account_id=bank.account,
        batch_ref="race",
        value_date=today,
        data=settlement_file([row_for(payment)]),
        actor="ops:tests",
    ).batch_id


def outcomes(app_engine: Engine, batch: UUID) -> tuple[int, int]:
    with app_engine.connect() as conn:
        matched = conn.execute(
            text(
                "SELECT count(*) FROM settlement_match m JOIN settlement_line l "
                "ON l.id = m.settlement_line_id WHERE l.batch_id = :id"
            ),
            {"id": batch},
        ).scalar_one()
        runs = conn.execute(
            text("SELECT count(*) FROM reconciliation_run WHERE batch_id = :id"), {"id": batch}
        ).scalar_one()
    return matched, runs


def race_two_runs(app_engine: Engine, admin_engine: Engine, batch: UUID) -> None:
    """`first` reconciles and holds its transaction open while `second` starts the same
    run; then `first` commits and `second` finishes."""
    with (
        ThreadPoolExecutor(max_workers=1) as pool,
        app_engine.connect() as second,
        app_engine.connect() as first,
    ):
        second.execute(text("SET LOCAL statement_timeout = '20s'"))
        second_pid: int = second.execute(text("SELECT pg_backend_pid()")).scalar_one()
        second.commit()
        with first.begin():
            reconcile(first, batch)

            def run_second() -> None:
                with domain_errors(), second.begin():
                    reconcile(second, batch)

            waiting = pool.submit(run_second)
            assert wait_until_blocked(admin_engine, second_pid)
        waiting.result(timeout=20)


def test_a_second_run_of_a_batch_waits_for_the_first_then_does_nothing(
    app_engine: Engine, admin_engine: Engine, bank: Bank
) -> None:
    batch = one_line_batch(app_engine, bank)
    race_two_runs(app_engine, admin_engine, batch)
    assert outcomes(app_engine, batch) == (1, 1)


def test_without_the_lock_the_unique_indexes_stop_the_second_run(
    app_engine: Engine, admin_engine: Engine, bank: Bank
) -> None:
    batch = one_line_batch(app_engine, bank)
    with lock_function_without_the_lock(admin_engine), pytest.raises(IntegrityError) as caught:
        race_two_runs(app_engine, admin_engine, batch)
    # It got past the "already reconciled" check and tried to match the line again.
    assert constraint_of(caught.value) in {
        "uq_settlement_match_settlement_line_id",
        "uq_settlement_match_payment_id",
    }
    assert outcomes(app_engine, batch) == (1, 1)


def test_a_run_posting_a_fee_and_another_posting_to_the_bank_take_turns(
    app_engine: Engine, admin_engine: Engine, bank: Bank
) -> None:
    """Both lock the bank account when their entries are checked, in account order, so
    one waits for the other and neither deadlocks."""
    with app_engine.begin() as conn:
        paid = awaiting(conn, bank, amount=10_000)
        other = open_account(conn, allow_negative=True)
        today = india_today(conn)
    before = service.balance(app_engine, bank.account).amount_minor
    batch = import_batch(
        app_engine,
        account_id=bank.account,
        batch_ref="fee-race",
        value_date=today,
        data=settlement_file([row_for(paid, amount=9_950)]),
        actor="ops:tests",
    ).batch_id
    with (
        ThreadPoolExecutor(max_workers=1) as pool,
        app_engine.connect() as poster,
        app_engine.connect() as run,
    ):
        poster.execute(text("SET LOCAL statement_timeout = '20s'"))
        poster_pid: int = poster.execute(text("SELECT pg_backend_pid()")).scalar_one()
        poster.commit()
        with run.begin():
            reconcile(run, batch)
            run_checks_now(run)  # the fee entry's check now holds the bank account's lock

            def post_to_the_bank() -> None:
                with poster.begin():
                    post(poster, [debit(bank.account, 300), credit(other, 300)])

            waiting = pool.submit(post_to_the_bank)
            assert wait_until_blocked(admin_engine, poster_pid)
        waiting.result(timeout=20)
    assert service.balance(app_engine, bank.account).amount_minor == before - 50 + 300
