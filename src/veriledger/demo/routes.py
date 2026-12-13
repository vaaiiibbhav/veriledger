"""A read-only page showing the demo client's latest payments as they post, with their
ledger lines, risk flags, settlement and open cases, and the bank files for their accounts.

The app mounts it only when VERILEDGER_DEMO_CLIENT_ID is set. It reads as the app role,
shows only that client's payments, and the page inserts every value as text."""

import threading
import time
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import UUID

from fastapi import APIRouter
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy import Engine, select, text

from veriledger.intake.models import PaymentTransaction
from veriledger.ledger.models import Account, JournalEntry, JournalLine
from veriledger.risk.models import Anomaly

STATIC = Path(__file__).parent / "static"
LATEST = 25
LATEST_FILES = 5
CACHE_SECONDS = 5.0
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
}
_FILES = {
    "": ("index.html", "text/html; charset=utf-8"),
    "app.js": ("app.js", "text/javascript; charset=utf-8"),
    "style.css": ("style.css", "text/css; charset=utf-8"),
}


SETTLEMENT = text(
    "SELECT payment_id, method, fee_minor FROM settlement_match WHERE payment_id = ANY(:ids)"
)
PAYMENT_EXCEPTIONS = text(
    "SELECT payment_id, kind FROM reconciliation_exception "
    "WHERE payment_id = ANY(:ids) AND kind IN ('LATE_SETTLEMENT', 'MISSING_IN_SETTLEMENT') "
    "ORDER BY id"
)
OPEN_CASES = text(
    "SELECT payment_id, kind FROM review_case_status "
    "WHERE payment_id = ANY(:ids) AND status = 'OPEN' ORDER BY case_id"
)
# The latest files for the external accounts among those payments, with how each ended.
FILES = text(
    "SELECT b.batch_ref, b.value_date, b.line_count AS lines,"
    " (SELECT count(*) FROM settlement_match m JOIN settlement_line l"
    "   ON l.id = m.settlement_line_id WHERE l.batch_id = b.id) AS matched,"
    " (SELECT coalesce(jsonb_object_agg(kind, n), '{}') FROM (SELECT x.kind, count(*) AS n"
    "   FROM reconciliation_exception x WHERE x.batch_id = b.id GROUP BY x.kind) counted)"
    "  AS exceptions,"
    " EXISTS (SELECT 1 FROM reconciliation_run r WHERE r.batch_id = b.id) AS reconciled "
    "FROM settlement_batch b JOIN account a ON a.id = b.account_id "
    "WHERE a.settles_externally AND a.id = ANY(:accounts) "
    "ORDER BY b.imported_at DESC, b.id LIMIT :limit"
)


def activity(engine: Engine, client_id: str) -> dict[str, Any]:
    """The client's latest payments, newest first, each with its entry's lines, flags and
    settlement, and the latest bank files for their accounts."""
    pay = PaymentTransaction
    with engine.connect() as conn:
        payments = conn.execute(
            select(
                pay.id, pay.kind, pay.amount_minor, pay.currency, pay.counterparty_ref,
                pay.debit_account_id, pay.credit_account_id, pay.state, pay.error_code,
                pay.created_at,
            )
            .where(pay.client_id == client_id)
            .order_by(pay.created_at.desc(), pay.id)
            .limit(LATEST)
        ).all()  # fmt: skip
        # A payment has at most one original entry; reversals are not shown.
        entries = {
            e.transaction_id: e
            for e in conn.execute(
                select(JournalEntry.id, JournalEntry.transaction_id, JournalEntry.posted_at)
                .where(JournalEntry.transaction_id.in_([p.id for p in payments]))
                .where(JournalEntry.reverses_entry_id.is_(None))
            )
        }
        entry_ids = [e.id for e in entries.values()]
        lines: dict[UUID, list[dict[str, Any]]] = defaultdict(list)
        for row in conn.execute(
            select(JournalLine.entry_id, Account.code, JournalLine.direction,
                   JournalLine.amount_minor)
            .join(Account, Account.id == JournalLine.account_id)
            .where(JournalLine.entry_id.in_(entry_ids))
            .order_by(JournalLine.id)
        ):  # fmt: skip
            lines[row.entry_id].append(
                {"account": row.code, "direction": str(row.direction),
                 "amount_minor": row.amount_minor}
            )  # fmt: skip
        flags: dict[UUID, list[str]] = defaultdict(list)
        for flag in conn.execute(
            select(Anomaly.entry_id, Anomaly.rule_code, Anomaly.anomaly_score)
            .where(Anomaly.entry_id.in_(entry_ids))
            .order_by(Anomaly.id)
        ):
            flags[flag.entry_id].append(flag.rule_code or f"MODEL {flag.anomaly_score:.2f}")
        accounts = {p.debit_account_id for p in payments} | {p.credit_account_id for p in payments}
        codes = {
            row.id: row.code
            for row in conn.execute(
                select(Account.id, Account.code).where(Account.id.in_(accounts))
            )
        }
        ids = [p.id for p in payments]
        settled = {
            row.payment_id: {"method": row.method, "fee_minor": row.fee_minor}
            for row in conn.execute(SETTLEMENT, {"ids": ids})
        }
        noted: dict[UUID, list[str]] = defaultdict(list)
        for row in conn.execute(PAYMENT_EXCEPTIONS, {"ids": ids}):
            noted[row.payment_id].append(row.kind)
        open_cases: dict[UUID, list[str]] = defaultdict(list)
        for row in conn.execute(OPEN_CASES, {"ids": ids}):
            open_cases[row.payment_id].append(row.kind)
        files = [
            row._asdict() | {"value_date": row.value_date.isoformat()}
            for row in conn.execute(FILES, {"accounts": list(accounts), "limit": LATEST_FILES})
        ]

    def shown(p: Any) -> dict[str, Any]:
        entry = entries.get(p.id)
        return {
            "id": str(p.id),
            "kind": p.kind.value,
            "amount_minor": p.amount_minor,
            "currency": p.currency,
            "counterparty": p.counterparty_ref,
            "debit_account": codes[p.debit_account_id],
            "credit_account": codes[p.credit_account_id],
            "state": p.state.value,
            "error_code": p.error_code,
            "accepted_at": p.created_at.isoformat(),
            "posted_at": entry.posted_at.isoformat() if entry else None,
            "lines": lines[entry.id] if entry else [],
            "flags": flags[entry.id] if entry else [],
            "settlement": settled.get(p.id),
            "settlement_notes": noted[p.id],
            "open_cases": open_cases[p.id],
        }

    return {"payments": [shown(p) for p in payments], "files": files}


def _cached(compute: Callable[[], dict[str, Any]]) -> Callable[[], dict[str, Any]]:
    """At most one database read per CACHE_SECONDS, however many visitors there are."""
    lock = threading.Lock()
    kept: tuple[float, dict[str, Any]] | None = None

    def get() -> dict[str, Any]:
        nonlocal kept
        with lock:
            if kept is None or time.monotonic() - kept[0] > CACHE_SECONDS:
                kept = (time.monotonic(), compute())
            return kept[1]

    return get


def router(engine: Engine, client_id: str) -> APIRouter:
    demo = APIRouter(prefix="/demo", include_in_schema=False)
    latest = _cached(lambda: activity(engine, client_id))

    @demo.get("/activity")
    def get_activity() -> JSONResponse:
        headers = {**SECURITY_HEADERS, "Cache-Control": f"public, max-age={int(CACHE_SECONDS)}"}
        return JSONResponse(latest(), headers=headers)

    for path, (name, media_type) in _FILES.items():
        demo.add_api_route(
            f"/{path}",
            lambda name=name, media_type=media_type: FileResponse(
                STATIC / name, media_type=media_type, headers=SECURITY_HEADERS
            ),
            methods=["GET"],
        )
    return demo
