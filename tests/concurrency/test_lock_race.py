"""Two sessions spending the same money, interleaved deterministically.

The "breaks without it" tests here must commit a weakened copy of the check function,
because other sessions cannot see uncommitted DDL. The original is restored in
`finally`. This is the one exception to the rolled-back-transaction rule.
"""

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from uuid import UUID

import psycopg
import pytest
from ledger_sql import (
    CHECK_DEFINITION,
    Line,
    balance,
    constraint_of,
    credit,
    debit,
    funded_wallet,
    open_account,
    post,
    redefine_check,
    run_checks_now,
    wait_for,
)
from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import IntegrityError, OperationalError

Spend = tuple[UUID, list[Line]]


@contextmanager
def check_function_without(admin_engine: Engine, fragment: str, replacement: str) -> Iterator[None]:
    """Commit a weakened check function, so other sessions use it; restore it afterwards."""
    with admin_engine.begin() as conn:
        original = redefine_check(conn, fragment, replacement)
    try:
        yield
    finally:
        with admin_engine.begin() as conn:
            conn.execution_options(no_parameters=True).exec_driver_sql(original)
            assert conn.execute(CHECK_DEFINITION).scalar_one() == original


@pytest.fixture
def spend(app_engine: Engine) -> Spend:
    """A wallet holding 100, and a posting that spends all of it."""
    with app_engine.begin() as conn:
        wallet, _ = funded_wallet(conn, 100)
        sink = open_account(conn)
    return wallet, [debit(wallet, 100), credit(sink, 100)]


def wait_until_blocked(admin_engine: Engine, pid: int) -> bool:
    query = text("SELECT wait_event_type FROM pg_stat_activity WHERE pid = :pid")

    def waiting() -> bool:
        with admin_engine.connect() as conn:
            return bool(conn.execute(query, {"pid": pid}).scalar() == "Lock")

    return wait_for(waiting)


def wallet_balance(engine: Engine, wallet: UUID) -> int:
    with engine.connect() as conn:
        return balance(conn, wallet)


def test_the_second_spender_waits_for_the_first_then_fails(
    app_engine: Engine, admin_engine: Engine, spend: Spend
) -> None:
    wallet, lines = spend
    # `second` is opened before `first`, so that `first` closes before it does and
    # releases its locks even if an assertion fails.
    with (
        ThreadPoolExecutor(max_workers=1) as pool,
        app_engine.connect() as second,
        app_engine.connect() as first,
    ):
        second.execute(text("SET LOCAL statement_timeout = '20s'"))
        second_pid: int = second.execute(text("SELECT pg_backend_pid()")).scalar_one()
        post(second, lines)
        post(first, lines)
        run_checks_now(first)  # passes and keeps the account locks

        waiting = pool.submit(run_checks_now, second)
        assert wait_until_blocked(admin_engine, second_pid)
        assert not waiting.done()
        first.commit()
        with pytest.raises(IntegrityError) as caught:
            waiting.result(timeout=20)
        assert constraint_of(caught.value) == "account_balance_sign"
    assert wallet_balance(app_engine, wallet) == 0


def commit_both(first: Connection, second: Connection) -> None:
    first.commit()
    second.commit()


def test_without_the_account_lock_both_spenders_succeed(
    app_engine: Engine, admin_engine: Engine, spend: Spend
) -> None:
    wallet, lines = spend
    with (
        check_function_without(admin_engine, "FOR NO KEY UPDATE", ""),
        app_engine.connect() as first,
        app_engine.connect() as second,
    ):
        post(first, lines)
        post(second, lines)
        run_checks_now(first)
        run_checks_now(second)  # does not wait, and cannot see the first spend
        commit_both(first, second)
    assert wallet_balance(app_engine, wallet) == -100


def test_with_plain_for_update_two_postings_deadlock(
    app_engine: Engine, admin_engine: Engine, spend: Spend
) -> None:
    """Why the check locks with NO KEY UPDATE: each session already holds the KEY SHARE
    lock taken by its lines' foreign keys, which FOR UPDATE conflicts with."""
    _, lines = spend
    errors: list[object] = []
    with (
        check_function_without(admin_engine, "FOR NO KEY UPDATE", "FOR UPDATE"),
        ThreadPoolExecutor(max_workers=1) as pool,
        app_engine.connect() as first,
        app_engine.connect() as second,
    ):
        first_pid: int = first.execute(text("SELECT pg_backend_pid()")).scalar_one()
        post(first, lines)
        post(second, lines)
        waiting = pool.submit(run_checks_now, first)
        assert wait_until_blocked(admin_engine, first_pid)
        try:
            run_checks_now(second)
        except OperationalError as error:
            errors.append(error.orig)
        second.rollback()  # whichever side was aborted, this lets the other finish
        try:
            waiting.result(timeout=20)
        except OperationalError as error:
            errors.append(error.orig)
    assert [type(error) for error in errors] == [psycopg.errors.DeadlockDetected]


def test_without_the_isolation_guard_a_stale_snapshot_double_spends(
    app_engine: Engine, admin_engine: Engine, spend: Spend
) -> None:
    wallet, lines = spend
    repeatable = app_engine.execution_options(isolation_level="REPEATABLE READ")
    with (
        check_function_without(admin_engine, "<> 'read committed'", "= 'no such level'"),
        repeatable.connect() as first,
        repeatable.connect() as second,
    ):
        post(first, lines)
        post(second, lines)  # takes its snapshot before the first spend commits
        commit_both(first, second)  # the lock is taken, and still no error is raised
    assert wallet_balance(app_engine, wallet) == -100
