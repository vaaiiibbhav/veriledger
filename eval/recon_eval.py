"""Measures reconciliation against settlement files that a seeded generator writes for
payments it posts to a fresh bank account.

    uv run --env-file .env python eval/recon_eval.py --seed 2026

Two files. The first, dated today in India, has 10,000 lines: exact and fee matches,
amount mismatches both ways, second lines for one payment, lines that name nothing but
have exactly one candidate, lines with two candidates, and lines for no payment at all.
The second, five days later (the window is three), settles some payments late, and the
payments still waiting are reported missing. Each planted case has the outcome ADR-0008
gives it, and the run counts how many cases got it. Labels say what the generator
planted. They never come from what the matcher answered.

It also times the import and the run of the 10,000-line file, on this machine.

It needs `veriledger_test` at the newest revision, which running the test suite leaves
behind. It writes to eval/runs/ only from a clean working tree, so that a run names
exactly the code that it measured.
"""

import argparse
import json
import os
import platform
import random
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import seeding
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, insert, text

from veriledger.config import require_database_url
from veriledger.db import make_engine
from veriledger.events.posting import post_payment
from veriledger.intake.models import PaymentTransaction
from veriledger.ledger import service
from veriledger.ledger.models import AccountType
from veriledger.reconciliation.service import import_batch, reconcile

ROOT = Path(__file__).resolve().parents[1]
RUNS = ROOT / "eval" / "runs"
TOLERANCE = 500
WINDOW = 3
LATER = 5  # days from the first file to the second
CASES = {  # planted case -> how many
    "exact": 6_800,
    "fee": 800,
    "mismatch": 300,
    "second line": 200,
    "unreferenced": 900,
    "ambiguous": 300,
    "no payment": 500,
    "late": 300,
    "absent": 300,
}
# The first file holds 10,000 lines: one per case but "late" and "absent", two per
# "second line".
WALLETS = 50
# What each case should end as, one entry per match or exception.
EXPECTED = {
    "exact": ["match:EXACT"],
    "fee": ["match:FEE"],
    "mismatch": ["exception:AMOUNT_MISMATCH"],
    "second line": ["exception:DUPLICATE_SETTLEMENT", "match:EXACT"],
    "unreferenced": ["match:UNREFERENCED"],
    # Neither candidate is guessed, so both are still waiting when the second file comes.
    "ambiguous": [
        "exception:AMBIGUOUS_MATCH",
        "exception:MISSING_IN_SETTLEMENT",
        "exception:MISSING_IN_SETTLEMENT",
    ],
    "no payment": ["exception:MISSING_INTERNALLY"],
    "late": ["exception:LATE_SETTLEMENT", "match:EXACT"],
    "absent": ["exception:MISSING_IN_SETTLEMENT"],
}
MEANING = (
    "Whether each settlement case the generator planted ends as ADR-0008 says it should. "
    "Every case is one the rules decide exactly, so the expected answer is all of them, "
    "and a miss is a bug. The timings are for one machine and say nothing about another."
)

Row = tuple[str, str, str, int]  # bank_ref, our_reference, direction, amount


@dataclass
class Case:
    kind: str
    direction: str
    amount: int  # every case's amount differs from every other case's
    payments: list[UUID] = field(default_factory=list)


def generate(seed: int) -> list[Case]:
    chance = random.Random(seed)  # noqa: S311  (reproducible test data, not a secret)
    kinds = [kind for kind, n in CASES.items() for _ in range(n)]
    amounts = chance.sample(range(10_000, 50_000_000), len(kinds))
    return [
        Case(kind, chance.choice(["IN", "OUT"]), amount)
        for kind, amount in zip(kinds, amounts, strict=True)
    ]


def _accounts(admin_engine: Engine, app_engine: Engine) -> tuple[UUID, list[UUID]]:
    def account(kind: AccountType, *, external: bool = False) -> UUID:
        return service.open_account(
            app_engine,
            code=f"EVAL-{uuid4()}",
            name="reconciliation evaluation",
            account_type=kind,
            currency="INR",
            allow_negative=True,
            settles_externally=external,
            actor="recon-eval",
        )

    bank, fees = account(AccountType.ASSET, external=True), account(AccountType.EXPENSE)
    with admin_engine.begin() as conn:
        conn.execute(
            text("INSERT INTO settlement_terms VALUES (:bank, 'INR', :fees, :tolerance, :window)"),
            {"bank": bank, "fees": fees, "tolerance": TOLERANCE, "window": WINDOW},
        )
    return bank, [account(AccountType.LIABILITY) for _ in range(WALLETS)]


def _post(app_engine: Engine, bank: UUID, wallets: list[UUID], cases: list[Case]) -> None:
    """Accept and post each case's payments as the posting worker does: two for an
    ambiguous case, none for a line with no payment."""
    chance = random.Random(len(cases))  # noqa: S311  (reproducible test data, not a secret)
    wanted = [
        case for case in cases for _ in range({"ambiguous": 2, "no payment": 0}.get(case.kind, 1))
    ]
    for start in range(0, len(wanted), 500):
        with service.domain_errors(), app_engine.begin() as conn:
            for case in wanted[start : start + 500]:
                wallet = chance.choice(wallets)
                debit, credit = (bank, wallet) if case.direction == "IN" else (wallet, bank)
                payment = uuid4()
                conn.execute(
                    insert(PaymentTransaction).values(
                        id=payment,
                        client_id="recon-eval",
                        external_ref=str(payment),
                        kind="PAYMENT" if case.direction == "IN" else "PAYOUT",
                        debit_account_id=debit,
                        credit_account_id=credit,
                        currency="INR",
                        amount_minor=case.amount,
                        counterparty_ref=None if case.direction == "IN" else "cp-eval",
                        description="reconciliation evaluation",
                        actor="recon-eval",
                    )
                )
                post_payment(conn, payment)
                case.payments.append(payment)


def _line_amount(case: Case, chance: random.Random) -> int:
    """What the bank says moved. A fee or a mismatch costs us `cost`."""
    if case.kind == "fee":
        cost = chance.randint(1, TOLERANCE)
    elif case.kind == "mismatch":
        cost = chance.choice([-chance.randint(1, 5_000), TOLERANCE + chance.randint(1, 5_000)])
    else:
        return case.amount
    return case.amount - cost if case.direction == "IN" else case.amount + cost


def _files(cases: list[Case], seed: int) -> tuple[list[Row], list[Row], dict[str, int]]:
    """Both files' rows, and the case of each line."""
    chance = random.Random(seed + 1)  # noqa: S311  (reproducible test data, not a secret)
    first: list[Row] = []
    second: list[Row] = []
    case_of_line: dict[str, int] = {}
    for n, case in enumerate(cases):
        if case.kind == "absent":
            continue
        if case.kind in {"unreferenced", "ambiguous"}:
            reference = ""
        elif case.kind == "no payment":
            reference = chance.choice(["", f"INV-{n}"])  # a reference naming nothing
        else:
            reference = str(case.payments[0])
        amount = _line_amount(case, chance)
        for copy in range(2 if case.kind == "second line" else 1):
            bank_ref = f"UTR{n:06d}{copy}"
            rows = second if case.kind == "late" else first
            rows.append((bank_ref, reference, case.direction, amount))
            case_of_line[bank_ref] = n
    chance.shuffle(first)
    return first, second, case_of_line


def _file(rows: list[Row]) -> bytes:
    lines = ["bank_ref,our_reference,type,amount,currency"]
    for bank_ref, reference, direction, amount in rows:
        kind = "CR" if direction == "IN" else "DR"
        lines.append(f"{bank_ref},{reference},{kind},{amount // 100}.{amount % 100:02d},INR")
    return ("\n".join(lines) + "\n").encode()


OUTCOMES = text(
    "SELECT l.bank_ref, m.payment_id, 'match:' || m.method AS outcome "
    "FROM settlement_match m JOIN settlement_line l ON l.id = m.settlement_line_id "
    "WHERE l.batch_id = ANY(:batches) "
    "UNION ALL SELECT l.bank_ref, x.payment_id, 'exception:' || x.kind "
    "FROM reconciliation_exception x LEFT JOIN settlement_line l ON l.id = x.settlement_line_id "
    "WHERE x.batch_id = ANY(:batches)"
)


def _score(
    app_engine: Engine, batches: list[UUID], cases: list[Case], case_of_line: dict[str, int]
) -> list[dict[str, Any]]:
    case_of_payment = {p: n for n, case in enumerate(cases) for p in case.payments}
    found: list[list[str]] = [[] for _ in cases]
    with app_engine.connect() as conn:
        for row in conn.execute(OUTCOMES, {"batches": batches}):
            # A row naming a line belongs to the line's case, otherwise to the payment's.
            n = case_of_line[row.bank_ref] if row.bank_ref else case_of_payment[row.payment_id]
            found[n].append(row.outcome)
    report = []
    for kind, count in CASES.items():
        numbers = [n for n, case in enumerate(cases) if case.kind == kind]
        report.append(
            {
                "planted": kind,
                "cases": count,
                "expected_outcomes": EXPECTED[kind],
                "as_expected": sum(sorted(found[n]) == EXPECTED[kind] for n in numbers),
                "outcomes_found": dict(Counter(o for n in numbers for o in found[n])),
            }
        )
    return report


def run_cases(
    admin_engine: Engine, app_engine: Engine, cases: list[Case], seed: int
) -> dict[str, Any]:
    bank, wallets = _accounts(admin_engine, app_engine)
    _post(app_engine, bank, wallets, cases)
    first, second, case_of_line = _files(cases, seed)
    with admin_engine.begin() as conn:
        conn.execute(text("ANALYZE payment_transaction, journal_entry, journal_line"))
        today = conn.execute(text("SELECT (now() AT TIME ZONE 'Asia/Kolkata')::date")).scalar_one()

    def load(rows: list[Row], days: int) -> UUID:
        return import_batch(
            app_engine,
            account_id=bank,
            batch_ref=f"eval-{seed}-{days}",
            value_date=today + timedelta(days=days),
            data=_file(rows),
            actor="recon-eval",
        ).batch_id

    def run(batch: UUID) -> None:
        with service.domain_errors(), app_engine.begin() as conn:
            reconcile(conn, batch)

    started = time.perf_counter()
    big = load(first, 0)
    imported = time.perf_counter()
    run(big)
    reconciled = time.perf_counter()
    later = load(second, LATER)
    run(later)

    report = _score(app_engine, [big, later], cases, case_of_line)
    return {
        "terms": {"fee_tolerance_minor": TOLERANCE, "settle_within_days": WINDOW},
        "dataset": {
            "cases": len(cases),
            "payments": sum(len(case.payments) for case in cases),
            "files": [
                {"value_date": "today in India", "lines": len(first)},
                {"value_date": f"{LATER} days later", "lines": len(second)},
            ],
        },
        "all_as_expected": all(r["as_expected"] == r["cases"] for r in report),
        "cases": report,
        "first_file_seconds": {
            "import": round(imported - started, 2),
            "reconcile": round(reconciled - imported, 2),
        },
    }


def _git(*args: str) -> str:
    return subprocess.run(  # noqa: S603  (git, with arguments from this file)
        ["git", *args],  # noqa: S607  (whichever git is on PATH)
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Measure reconciliation on planted files.")
    parser.add_argument("--seed", type=int, required=True)
    parser.add_argument("--dry-run", action="store_true", help="print the report, write no file")
    args = parser.parse_args(argv)
    if not args.dry_run and _git("status", "--porcelain"):
        sys.stderr.write("commit first: a run has to name the code that it measured\n")
        return 1

    admin_engine, app_engine = (
        make_engine(require_database_url(name).set(database=seeding.TEST_DATABASE))
        for name in ("VERILEDGER_MIGRATIONS_DATABASE_URL", "VERILEDGER_DATABASE_URL")
    )
    try:
        return _evaluate(admin_engine, app_engine, args.seed, write=not args.dry_run)
    finally:
        admin_engine.dispose()
        app_engine.dispose()


def _evaluate(admin_engine: Engine, app_engine: Engine, seed: int, *, write: bool) -> int:
    head = ScriptDirectory.from_config(Config(str(ROOT / "alembic.ini"))).get_current_head()
    with admin_engine.connect() as conn:  # the app role cannot read the revision
        at_revision = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        server = conn.execute(text("SHOW server_version")).scalar_one()
    if at_revision != head:
        sys.stderr.write(f"{seeding.TEST_DATABASE} is at {at_revision}, not {head}\n")
        return 1

    commit = _git("rev-parse", "HEAD")
    report = {
        "what_this_measures": MEANING,
        "run": {
            "seed": seed,
            "git_commit": commit,
            "date": datetime.now(UTC).date().isoformat(),
            "machine": f"{platform.system()} {platform.release()}, {os.cpu_count()} CPUs",
            "python": platform.python_version(),
            "postgresql": server,
        },
        **run_cases(admin_engine, app_engine, generate(seed), seed),
    }
    written = json.dumps(report, indent=2) + "\n"
    sys.stdout.write(written)
    if write:
        RUNS.mkdir(exist_ok=True)
        path = RUNS / f"reconciliation-seed{seed}-{commit[:7]}.json"
        with path.open("x", encoding="utf-8", newline="\n") as file:  # never overwrite
            file.write(written)
        sys.stderr.write(f"wrote {path.as_posix()}\n")
    return 0 if report["all_as_expected"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
