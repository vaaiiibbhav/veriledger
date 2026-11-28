"""Many sessions at once, through the real posting service, one connection per thread.

Each test compares the complete multiset of outcomes, so one deadlock (40P01) or any
other unexpected error fails it. Lock behaviour itself is pinned down by the
deterministic tests in test_lock_race.py.
"""

import threading
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from uuid import UUID, uuid4

import pytest
from ledger_sql import entries_touching, inr, wait_for
from sqlalchemy import URL, Connection, Engine, create_engine, event, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import NullPool

from veriledger.ledger import errors, service
from veriledger.ledger.models import AccountType
from veriledger.ledger.service import LineSpec, PostResult, credit, debit

Job = Callable[[], PostResult]


@pytest.fixture
def storm_engine(migrated_db: None, app_test_url: URL) -> Iterator[Engine]:
    """A new connection for every checkout; a hang fails instead of blocking the run."""
    engine = create_engine(
        app_test_url,
        poolclass=NullPool,
        connect_args={"connect_timeout": 10, "options": "-c statement_timeout=30000"},
    )
    yield engine
    engine.dispose()


@contextmanager
def commits_released_together(engine: Engine, parties: int) -> Iterator[None]:
    """Hold every transaction just before COMMIT until `parties` of them are there."""
    barrier = threading.Barrier(parties, timeout=30)
    arrived: list[int] = []

    def wait_before_commit(_: Connection) -> None:
        arrived.append(barrier.wait())

    event.listen(engine, "commit", wait_before_commit)
    try:
        yield
    finally:
        event.remove(engine, "commit", wait_before_commit)
    assert len(arrived) >= parties, "the transactions never overlapped at commit"


def outcome(job: Job) -> tuple[str, UUID | None]:
    try:
        result = job()
    except errors.LedgerError as error:
        return error.code, None
    except DBAPIError as error:
        return f"database error {getattr(error.orig, 'sqlstate', '?')}", None
    return ("replayed" if result.replayed else "posted"), result.entry_id


def run_at_once(jobs: Sequence[Job]) -> list[tuple[str, UUID | None]]:
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        return list(pool.map(outcome, jobs))


def tally(results: list[tuple[str, UUID | None]]) -> Counter[str]:
    return Counter(label for label, _ in results)


def new_account(engine: Engine, account_type: AccountType = AccountType.LIABILITY) -> UUID:
    return service.open_account(
        engine, code=f"C-{uuid4()}", name="Storm", account_type=account_type, currency="INR"
    )


def poster(engine: Engine, lines: Sequence[LineSpec], key: str | None = None) -> Job:
    def job() -> PostResult:
        return service.post_entry(
            engine,
            client_id="storm",
            idempotency_key=key or str(uuid4()),
            actor="storm",
            description="storm",
            lines=lines,
        )

    return job


def fund(engine: Engine, wallet: UUID, amount: int) -> None:
    cash = new_account(engine, AccountType.ASSET)
    poster(engine, (debit(cash, inr(amount)), credit(wallet, inr(amount))))()


def test_double_spend_storm_lets_exactly_one_spend_through(storm_engine: Engine) -> None:
    wallet, sink = new_account(storm_engine), new_account(storm_engine)
    fund(storm_engine, wallet, 100)
    spend = (debit(wallet, inr(100)), credit(sink, inr(100)))

    with commits_released_together(storm_engine, parties=20):
        results = run_at_once([poster(storm_engine, spend) for _ in range(20)])

    assert tally(results) == Counter({"posted": 1, "INSUFFICIENT_FUNDS": 19})
    assert service.balance(storm_engine, wallet) == inr(0)
    assert service.balance(storm_engine, sink) == inr(100)
    assert entries_touching(storm_engine, sink) == 1


def started_together(jobs: Sequence[Job]) -> list[Job]:
    # Duplicates of one key block on its first statement, so they cannot all reach
    # COMMIT; the barrier goes at the start instead.
    barrier = threading.Barrier(len(jobs), timeout=30)

    def wrap(job: Job) -> Job:
        def run() -> PostResult:
            barrier.wait()
            return job()

        return run

    return [wrap(job) for job in jobs]


@contextmanager
def first_commit_held_until_queued(
    engine: Engine, admin_engine: Engine, waiters: int
) -> Iterator[None]:
    """Hold the first COMMIT until `waiters` transactions are waiting on it, so the
    duplicates really do arrive while the first request is still open."""
    first = threading.Lock()
    queued: list[bool] = []
    count_waiters = text(
        "SELECT count(*) FROM pg_locks WHERE locktype = 'transactionid' AND NOT granted"
    )

    def enough_waiting() -> bool:
        with admin_engine.connect() as conn:
            return bool(conn.execute(count_waiters).scalar_one() >= waiters)

    def hold(_: Connection) -> None:
        if first.acquire(blocking=False):
            queued.append(wait_for(enough_waiting, seconds=30))

    event.listen(engine, "commit", hold)
    try:
        yield
    finally:
        event.remove(engine, "commit", hold)
    assert queued == [True], "the duplicates never queued behind the first request"


def test_idempotency_storm_posts_once_and_replays_the_rest(
    storm_engine: Engine, admin_engine: Engine
) -> None:
    wallet, sink = new_account(storm_engine), new_account(storm_engine)
    fund(storm_engine, wallet, 100)
    spend = (debit(wallet, inr(60)), credit(sink, inr(60)))
    key = str(uuid4())

    with first_commit_held_until_queued(storm_engine, admin_engine, waiters=49):
        results = run_at_once([poster(storm_engine, spend, key) for _ in range(50)])

    assert tally(results) == Counter({"posted": 1, "replayed": 49})
    assert len({entry for _, entry in results}) == 1
    assert entries_touching(storm_engine, sink) == 1
    assert service.balance(storm_engine, wallet) == inr(40)


def test_duplicates_of_a_failing_request_all_fail_and_leave_the_key_free(
    storm_engine: Engine,
) -> None:
    """When the request holding the key rolls back, a waiting duplicate takes over."""
    wallet, sink = new_account(storm_engine), new_account(storm_engine)
    overdraft = (debit(wallet, inr(1)), credit(sink, inr(1)))
    key = str(uuid4())

    results = run_at_once(
        started_together([poster(storm_engine, overdraft, key) for _ in range(20)])
    )

    assert tally(results) == Counter({"INSUFFICIENT_FUNDS": 20})
    fund(storm_engine, wallet, 1)
    assert outcome(poster(storm_engine, overdraft, key))[0] == "posted"


def test_opposite_direction_transfers_never_deadlock(storm_engine: Engine) -> None:
    a, b = new_account(storm_engine), new_account(storm_engine)
    fund(storm_engine, a, 1_000)
    fund(storm_engine, b, 1_000)
    forward = (debit(a, inr(7)), credit(b, inr(7)))
    backward = (debit(b, inr(7)), credit(a, inr(7)))
    results: list[tuple[str, UUID | None]] = []

    for _ in range(100):
        with commits_released_together(storm_engine, parties=2):
            results += run_at_once([poster(storm_engine, forward), poster(storm_engine, backward)])

    assert tally(results) == Counter({"posted": 200})
    assert (service.balance(storm_engine, a), service.balance(storm_engine, b)) == (
        inr(1_000),
        inr(1_000),
    )
