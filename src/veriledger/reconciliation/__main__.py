"""Settlement commands, all as the app role (ADR-0008):

    python -m veriledger.reconciliation worker
    python -m veriledger.reconciliation import --account DEMO-BANK --batch-ref <ref> \\
        --value-date 2026-12-10 settlement.csv
    python -m veriledger.reconciliation exceptions --batch <id>

An import only stores the file; the worker reconciles it. Settlement terms are set with
the operator CLI, which needs the admin login.
"""

import argparse
import json
import os
import sys
from collections.abc import Sequence
from datetime import date
from pathlib import Path
from uuid import UUID

from redis import Redis
from sqlalchemy import Engine, text

from veriledger.config import ConfigError, require_database_url
from veriledger.db import make_engine
from veriledger.events import consumer, loop
from veriledger.ledger.errors import AccountNotFoundError, LedgerError
from veriledger.reconciliation.parsing import MAX_FILE_BYTES, SettlementFileError
from veriledger.reconciliation.service import RECONCILIATION, import_batch

ACTOR = "ops-cli"

ACCOUNT = text("SELECT id FROM account WHERE code = :code")
EXCEPTIONS = text(
    "SELECT x.kind, l.line_number, l.bank_ref, x.payment_id, x.evidence "
    "FROM reconciliation_exception x "
    "LEFT JOIN settlement_line l ON l.id = x.settlement_line_id "
    "WHERE x.batch_id = :batch ORDER BY l.line_number NULLS LAST, x.id"
)


def reconciliation_steps(engine: Engine, redis: Redis) -> loop.Step:
    name = f"reconciliation-{os.getpid()}"

    def step() -> float:
        consumer.consume_once(engine, redis, RECONCILIATION, consumer=name, block_ms=1000)
        return 0.0  # it waited for messages itself

    return step


def _import(engine: Engine, args: argparse.Namespace) -> int:
    with Path(args.file).open("rb") as file:
        data = file.read(MAX_FILE_BYTES + 1)  # one byte more, so the parser refuses it
    with engine.connect() as conn:
        account = conn.execute(ACCOUNT, {"code": args.account}).scalar_one_or_none()
    if account is None:
        raise AccountNotFoundError
    result = import_batch(
        engine,
        account_id=account,
        batch_ref=args.batch_ref,
        value_date=args.value_date,
        data=data,
        actor=ACTOR,
    )
    note = "" if result.created else " (already imported)"
    sys.stdout.write(f"{result.batch_id}{note}\n")
    return 0


def _exceptions(engine: Engine, args: argparse.Namespace) -> int:
    """One JSON object per line. The bank's references were checked on import to hold
    no control characters, and JSON escapes the rest."""
    with engine.connect() as conn:
        for row in conn.execute(EXCEPTIONS, {"batch": args.batch}):
            report = row._asdict() | {"payment_id": row.payment_id and str(row.payment_id)}
            sys.stdout.write(json.dumps(report) + "\n")
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m veriledger.reconciliation")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("worker", help="reconcile imported batches as they arrive")

    load = commands.add_parser("import", help="store a bank's settlement file")
    load.add_argument("--account", required=True, metavar="CODE")
    load.add_argument("--batch-ref", required=True)
    load.add_argument("--value-date", type=date.fromisoformat, required=True)
    load.add_argument("file")
    load.set_defaults(run=_import)

    report = commands.add_parser("exceptions", help="list a batch's exceptions")
    report.add_argument("--batch", type=UUID, required=True)
    report.set_defaults(run=_exceptions)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "worker":
        loop.run("reconciliation", reconciliation_steps)
        return 0
    try:
        engine = make_engine(require_database_url("VERILEDGER_DATABASE_URL"))
        try:
            status: int = args.run(engine, args)
        finally:
            engine.dispose()
    except LedgerError as error:
        sys.stderr.write(f"{error.code}: {error.message}\n")
        return 1
    except (ConfigError, SettlementFileError, OSError) as error:
        sys.stderr.write(f"{error}\n")
        return 1
    return status


if __name__ == "__main__":
    raise SystemExit(main())
