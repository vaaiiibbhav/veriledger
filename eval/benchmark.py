"""Measures payment intake and posting end to end on one machine.

    uv run --env-file .env python eval/benchmark.py

It starts the API (one uvicorn process), the relay and the posting worker against the
test database and Redis database 15, submits payments over HTTP from a few client
threads, and waits until every payment has posted. It reports:

- how many payments per second the API accepted, and how long each POST took;
- how long each payment waited between being accepted and being posted (the payment's
  `created_at` to its journal entry's `posted_at`, both from the database clock).

One posting worker runs, and every payment moves money out of one shared cash
account, which each posting locks: postings run one at a time. The API accepts faster
than that, so the wait before posting is mostly time in the queue, and grows with the
number of payments. The risk worker is not started: it is advisory and off the
posting path, though the relay still sends its events. All processes, Postgres and
Redis share one machine, so the numbers describe that machine and nothing else.

It needs `veriledger_test` at the newest revision, which running the test suite leaves
behind, and first closes any events the tests left open. It writes to eval/runs/ only
from a clean working tree, so that a run names exactly the code that it measured.
"""

import argparse
import http.client
import json
import os
import platform
import socket
import statistics
import subprocess
import sys
import threading
import time
from collections.abc import Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID, uuid4

import seeding
from alembic.config import Config
from alembic.script import ScriptDirectory
from redis import Redis
from sqlalchemy import Engine, text

from veriledger import ops
from veriledger.config import require_database_url, require_env
from veriledger.db import make_engine
from veriledger.ledger import service
from veriledger.ledger.models import AccountType

ROOT = Path(__file__).resolve().parent.parent
RUNS = ROOT / "eval" / "runs"
REDIS_DATABASE = 15  # the tests' database: never the one a developer's workers use
WALLETS = 50


def _git(*args: str) -> str:
    return subprocess.run(  # noqa: S603  (git, with arguments from this file)
        ["git", *args],  # noqa: S607  (whichever git is on PATH)
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
        return port


@contextmanager
def _processes(env: dict[str, str], port: int) -> Iterator[None]:
    """Start the API, the relay and the posting worker; stop them on the way out."""
    commands = [
        [sys.executable, "-m", "uvicorn", "veriledger.app:create_app", "--factory",
         "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
        [sys.executable, "-m", "veriledger.events", "relay"],
        [sys.executable, "-m", "veriledger.events", "posting"],
    ]  # fmt: skip
    started = [subprocess.Popen(c, env=env, cwd=ROOT) for c in commands]  # noqa: S603
    try:
        deadline = time.monotonic() + 30
        while not _ready(port):
            if time.monotonic() > deadline or any(p.poll() is not None for p in started):
                raise RuntimeError("the processes did not start")
            time.sleep(0.2)
        yield
    finally:
        for process in started:
            process.terminate()
        for process in started:
            process.wait(timeout=30)


def _ready(port: int) -> bool:
    try:
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        connection.request("GET", "/ready")
        return connection.getresponse().status == 200
    except OSError:
        return False


def _submit(port: int, token: str, bodies: Sequence[dict[str, Any]]) -> list[float]:
    """POST each body on one kept-alive connection. Returns each request's seconds."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    took = []
    for body in bodies:
        headers = {
            "Authorization": f"Bearer {token}",
            "Idempotency-Key": body["external_ref"],
            "Content-Type": "application/json",
        }
        start = time.perf_counter()
        connection.request("POST", "/v1/transactions", json.dumps(body), headers)
        response = connection.getresponse()
        response.read()
        took.append(time.perf_counter() - start)
        if response.status != 202:
            raise RuntimeError(f"the API answered {response.status}")
    connection.close()
    return took


def _wait_until_posted(engine: Engine, refs: list[str], timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while True:
        with engine.connect() as conn:
            waiting = conn.execute(
                text(
                    "SELECT count(*) FROM payment_transaction "
                    "WHERE external_ref = ANY(:refs) AND state = 'ACCEPTED'"
                ),
                {"refs": refs},
            ).scalar_one()
        if waiting == 0:
            return
        if time.monotonic() > deadline:
            raise RuntimeError(f"{waiting} payments were still waiting after {timeout} s")
        time.sleep(0.5)


def _lags(engine: Engine, refs: list[str]) -> list[float]:
    with engine.connect() as conn:
        return list(
            conn.execute(
                text(
                    "SELECT extract(epoch FROM e.posted_at - p.created_at)::float8 "
                    "FROM payment_transaction p JOIN journal_entry e "
                    "ON e.transaction_id = p.id AND e.reverses_entry_id IS NULL "
                    "WHERE p.external_ref = ANY(:refs)"
                ),
                {"refs": refs},
            ).scalars()
        )


def _summary(seconds: list[float]) -> dict[str, float]:
    cuts = statistics.quantiles(seconds, n=100, method="inclusive")
    return {
        "p50_ms": round(cuts[49] * 1000, 1),
        "p95_ms": round(cuts[94] * 1000, 1),
        "p99_ms": round(cuts[98] * 1000, 1),
        "max_ms": round(max(seconds) * 1000, 1),
    }


def _accounts(app_engine: Engine) -> tuple[UUID, list[UUID]]:
    def account(kind: AccountType, allow_negative: bool) -> UUID:
        return service.open_account(
            app_engine,
            code=f"BENCH-{uuid4()}",
            name="Benchmark account",
            account_type=kind,
            currency="INR",
            allow_negative=allow_negative,
            actor="benchmark",
        )

    cash = account(AccountType.ASSET, allow_negative=True)
    return cash, [account(AccountType.LIABILITY, allow_negative=False) for _ in range(WALLETS)]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Measure payment intake and posting.")
    parser.add_argument("--payments", type=int, default=2000)
    parser.add_argument("--clients", type=int, default=8)
    parser.add_argument("--dry-run", action="store_true", help="print the report, write no file")
    args = parser.parse_args(argv)
    if not args.dry_run and _git("status", "--porcelain"):
        sys.stderr.write("commit first: a run has to name the code that it measured\n")
        return 1

    admin_url, app_url = (
        require_database_url(name).set(database=seeding.TEST_DATABASE)
        for name in ("VERILEDGER_MIGRATIONS_DATABASE_URL", "VERILEDGER_DATABASE_URL")
    )
    redis_url = urlunsplit(
        urlsplit(require_env("VERILEDGER_REDIS_URL"))._replace(path=f"/{REDIS_DATABASE}")
    )
    env = {
        **os.environ,
        "VERILEDGER_DATABASE_URL": app_url.render_as_string(hide_password=False),
        "VERILEDGER_REDIS_URL": redis_url,
    }
    env.pop("VERILEDGER_MIGRATIONS_DATABASE_URL")  # the API and workers never get it
    admin_engine, app_engine = make_engine(admin_url), make_engine(app_url)
    try:
        return _measure(admin_engine, app_engine, env, args)
    finally:
        admin_engine.dispose()
        app_engine.dispose()


def _measure(
    admin_engine: Engine, app_engine: Engine, env: dict[str, str], args: argparse.Namespace
) -> int:
    head = ScriptDirectory.from_config(Config(str(ROOT / "alembic.ini"))).get_current_head()
    with admin_engine.connect() as conn:  # the app role cannot read the revision
        at_revision = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        server = conn.execute(text("SHOW server_version")).scalar_one()
    if at_revision != head:
        sys.stderr.write(f"{seeding.TEST_DATABASE} is at {at_revision}, not {head}\n")
        return 1
    # Start with no backlog: the test suite leaves events open, and the workers would
    # spend this run on them. The test database only, as the admin role.
    with admin_engine.begin() as conn:
        closed = conn.execute(
            text(
                "UPDATE outbox_events SET processed_at = now() "
                "WHERE processed_at IS NULL AND dead_lettered_at IS NULL"
            )
        ).rowcount
    sys.stderr.write(f"closed {closed} events left open in {seeding.TEST_DATABASE}\n")
    Redis.from_url(env["VERILEDGER_REDIS_URL"]).flushdb()

    run = uuid4().hex[:8]
    token = ops.create_key(
        admin_engine, client_id=f"benchmark-{run}", scopes=["transactions:write"]
    )
    cash, wallets = _accounts(app_engine)
    bodies: list[dict[str, Any]] = [
        {
            "external_ref": f"bench-{run}-{n}",
            "kind": "PAYMENT",
            "debit_account_id": str(cash),
            "credit_account_id": str(wallets[n % WALLETS]),
            "amount_minor": 100 + n % 900,
            "currency": "INR",
        }
        for n in range(args.payments)
    ]
    refs = [str(b["external_ref"]) for b in bodies]
    port = _free_port()
    with _processes(env, port):
        lock = threading.Lock()
        latencies: list[float] = []

        def client(share: Sequence[dict[str, Any]]) -> None:
            took = _submit(port, token, share)
            with lock:
                latencies.extend(took)

        start = time.perf_counter()
        with ThreadPoolExecutor(args.clients) as pool:
            list(pool.map(client, [bodies[i :: args.clients] for i in range(args.clients)]))
        submitted = time.perf_counter() - start
        _wait_until_posted(app_engine, refs, timeout=600)
        everything = time.perf_counter() - start
    lags = _lags(app_engine, refs)
    if len(lags) != args.payments:
        sys.stderr.write(f"{len(lags)} of {args.payments} payments have an entry\n")
        return 1

    commit = _git("rev-parse", "HEAD")
    report = {
        "what_this_measures": " ".join(" ".join((__doc__ or "").split("\n\n")[2:5]).split()),
        "run": {
            "git_commit": commit,
            "date": datetime.now(UTC).date().isoformat(),
            "machine": f"{platform.system()} {platform.release()}, {os.cpu_count()} CPUs",
            "python": platform.python_version(),
            "postgresql": server,
            "payments": args.payments,
            "client_threads": args.clients,
            "wallets": WALLETS,
        },
        "intake": {
            "accepted_per_second": round(args.payments / submitted, 1),
            "post_latency": _summary(latencies),
        },
        "posting": {
            "posted_per_second": round(args.payments / everything, 1),
            "accept_to_posted": _summary(lags),
        },
    }
    written = json.dumps(report, indent=2) + "\n"
    sys.stdout.write(written)
    if not args.dry_run:
        RUNS.mkdir(exist_ok=True)
        path = RUNS / f"benchmark-{commit[:7]}.json"
        with path.open("x", encoding="utf-8", newline="\n") as file:  # never overwrite
            file.write(written)
        sys.stderr.write(f"wrote {path.as_posix()}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
