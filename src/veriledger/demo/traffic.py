"""Synthetic traffic for the public demo, run as: python -m veriledger.demo

Every couple of minutes it submits a payment through the real API, as the demo client:
mostly deposits into three wallets and payouts to a handful of vendors, sometimes the
same payout twice (a duplicate flag) or a payout larger than the wallet holds (a
rejection). Money moves through DEMO-BANK, an account held at a bank (ADR-0008). Once
the payments have posted, it plays the bank: it imports a settlement file for them,
with the odd fee, mismatch, unknown line or payment left for the next file. It opens
its accounts on first start, as the app role; `python -m veriledger.demo accounts` does
only that, so that the operator can set DEMO-BANK's settlement terms first.

Needs VERILEDGER_DATABASE_URL, VERILEDGER_DEMO_API_URL and VERILEDGER_DEMO_API_KEY (a key
with the transactions:write scope for the demo client).
"""

import csv
import http.client
import io
import json
import logging
import random
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from sqlalchemy import Engine, select, text
from sqlalchemy.exc import SQLAlchemyError

from veriledger.config import require_database_url, require_env
from veriledger.db import make_engine
from veriledger.ledger import errors, service
from veriledger.ledger.models import Account, AccountType
from veriledger.reconciliation.parsing import HEADER
from veriledger.reconciliation.service import import_batch

log = logging.getLogger("veriledger.demo")

INTERVAL_SECONDS = 120
POSTING_WAIT_SECONDS = 30  # how long to wait for this round's payments to post
BANK, BANK_FEES, BANK_DIFFERENCES = "DEMO-BANK", "DEMO-BANK-FEES", "DEMO-BANK-DIFFERENCES"
FEE_TOLERANCE_MINOR = 500  # what docs/operations.md sets as DEMO-BANK's terms
WALLETS = ("DEMO-WALLET-A", "DEMO-WALLET-B", "DEMO-WALLET-C")
VENDORS = ("vendor-books", "vendor-cloud", "vendor-coffee", "vendor-rent", "vendor-travel")


@dataclass(frozen=True)
class Accounts:
    bank: UUID
    wallets: dict[str, UUID]


@dataclass(frozen=True)
class Waiting:
    """A posted payment on DEMO-BANK that no bank file has named yet."""

    id: UUID
    kind: str
    amount_minor: int


@dataclass(frozen=True)
class BankLine:
    bank_ref: str
    reference: str  # empty for a line the bank cannot tie to a payment
    direction: str
    amount_minor: int


def open_accounts(engine: Engine) -> Accounts:
    """The demo's accounts, opened on first use. Safe to run again."""

    def ensure(code: str, kind: AccountType, allow_negative: bool, external: bool = False) -> UUID:
        try:
            return service.open_account(
                engine, code=code, name=code.title().replace("-", " "), account_type=kind,
                currency="INR", allow_negative=allow_negative, settles_externally=external,
                actor="demo",
            )  # fmt: skip
        except errors.DuplicateAccountCodeError:
            with engine.connect() as conn:
                found: UUID = conn.execute(
                    select(Account.id).where(Account.code == code)
                ).scalar_one()
                return found

    bank = ensure(BANK, AccountType.ASSET, allow_negative=True, external=True)
    ensure(BANK_FEES, AccountType.EXPENSE, allow_negative=True)
    ensure(BANK_DIFFERENCES, AccountType.EXPENSE, allow_negative=True)
    return Accounts(bank, {w: ensure(w, AccountType.LIABILITY, False) for w in WALLETS})


def next_payments(
    chance: random.Random, accounts: Accounts, balances: dict[str, int]
) -> list[dict[str, Any]]:
    """What to submit this round. Amounts are minor units of INR."""
    wallet = chance.choice(WALLETS)
    roll = chance.random()
    if roll < 0.40 or balances[wallet] < 50_000:
        return [_payment(accounts.bank, accounts.wallets[wallet], chance.randint(5, 50) * 10_000)]
    payout = _payout(accounts, wallet, chance.choice(VENDORS), chance.randint(1, 20) * 1_000)
    if roll < 0.88:
        return [payout]
    if roll < 0.95:
        return [payout, {**payout, "external_ref": f"demo-{uuid4()}"}]  # the same payout twice
    return [{**payout, "amount_minor": balances[wallet] + 1}]  # more than the wallet holds


def _payment(debit: UUID, credit: UUID, amount: int) -> dict[str, Any]:
    return {
        "external_ref": f"demo-{uuid4()}",
        "kind": "PAYMENT",
        "debit_account_id": str(debit),
        "credit_account_id": str(credit),
        "amount_minor": amount,
        "currency": "INR",
        "description": "demo deposit",
    }


def _payout(accounts: Accounts, wallet: str, vendor: str, amount: int) -> dict[str, Any]:
    return {
        **_payment(accounts.wallets[wallet], accounts.bank, amount),
        "kind": "PAYOUT",
        "counterparty_ref": vendor,
        "description": f"payout to {vendor}",
    }


def settlement_lines(chance: random.Random, waiting: Sequence[Waiting]) -> list[BankLine]:
    """The bank's file for these payments. Most lines agree; a deposit sometimes arrives
    less a small fee, a payout sometimes costs more than any fee explains, a payment
    sometimes waits for the next file, and a line sometimes names nothing."""
    lines = []
    for payment in waiting:
        roll = chance.random()
        if roll < 0.08:
            continue  # in the next file
        amount, direction = payment.amount_minor, "IN" if payment.kind == "PAYMENT" else "OUT"
        if direction == "IN" and roll > 0.85:
            amount -= chance.randint(100, FEE_TOLERANCE_MINOR)
        elif direction == "OUT" and roll > 0.97:
            amount += FEE_TOLERANCE_MINOR + chance.randint(1, 10_000)
        lines.append(BankLine(f"UTR{uuid4().hex[:16]}", str(payment.id), direction, amount))
    if chance.random() < 0.1:
        # Paise, which no demo payment has, so that it cannot pass for one by amount.
        amount = chance.randint(10, 999) * 100 + chance.randint(1, 99)
        lines.append(BankLine(f"UTR{uuid4().hex[:16]}", "", "IN", amount))
    return lines


WAITING = text(
    "SELECT p.id, p.kind, p.amount_minor FROM payment_transaction p "
    "WHERE p.state = 'AWAITING_SETTLEMENT' AND :bank IN (p.debit_account_id, p.credit_account_id) "
    "AND NOT EXISTS (SELECT 1 FROM settlement_line l JOIN settlement_batch b ON b.id = l.batch_id "
    " WHERE b.account_id = :bank AND l.our_reference = p.id::text) "
    "ORDER BY p.created_at"
)
TODAY = text("SELECT (now() AT TIME ZONE 'Asia/Kolkata')::date")
UNPOSTED = text(
    "SELECT EXISTS (SELECT 1 FROM payment_transaction WHERE state = 'ACCEPTED' "
    "AND :bank IN (debit_account_id, credit_account_id))"
)


def wait_for_posting(engine: Engine, accounts: Accounts) -> None:
    """Until no payment on DEMO-BANK is still waiting for the posting worker, or the time
    runs out; a payment that misses this file goes in the next one."""
    deadline = time.monotonic() + POSTING_WAIT_SECONDS
    while time.monotonic() < deadline:
        with engine.connect() as conn:
            if not conn.execute(UNPOSTED, {"bank": accounts.bank}).scalar_one():
                return
        time.sleep(1)


def settle(engine: Engine, chance: random.Random, accounts: Accounts) -> UUID | None:
    """Import a bank file for the payments waiting on DEMO-BANK. The reconciliation
    worker takes it from there. None if no payment was waiting."""
    with engine.connect() as conn:
        waiting = [Waiting(*row) for row in conn.execute(WAITING, {"bank": accounts.bank})]
        today: date = conn.execute(TODAY).scalar_one()
    if not waiting:
        return None
    out = io.StringIO(newline="")
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(HEADER)
    for line in settlement_lines(chance, waiting):
        kind = "CR" if line.direction == "IN" else "DR"
        amount = f"{line.amount_minor // 100}.{line.amount_minor % 100:02d}"
        writer.writerow([line.bank_ref, line.reference, kind, amount, "INR"])
    return import_batch(
        engine,
        account_id=accounts.bank,
        batch_ref=f"DEMO-{uuid4().hex[:12]}",
        value_date=today,
        data=out.getvalue().encode(),
        actor="demo",
    ).batch_id


def submit(api_url: str, api_key: str, body: dict[str, Any]) -> int:
    parts = urlsplit(api_url)
    connection = http.client.HTTPConnection(parts.hostname or "", parts.port or 80, timeout=10)
    try:
        connection.request(
            "POST",
            "/v1/transactions",
            json.dumps(body),
            {
                "Authorization": f"Bearer {api_key}",
                "Idempotency-Key": body["external_ref"],
                "Content-Type": "application/json",
            },
        )
        response = connection.getresponse()
        response.read()
        return response.status
    finally:
        connection.close()


def one_round(
    engine: Engine, chance: random.Random, accounts: Accounts, api_url: str, api_key: str
) -> None:
    """Submit this round's payments, then settle what has posted. If the database or the
    API fails, skip the round."""
    try:
        balances = {w: service.balance(engine, a).amount_minor for w, a in accounts.wallets.items()}
        for body in next_payments(chance, accounts, balances):
            status = submit(api_url, api_key, body)
            log.info("submitted %s %s: %s", body["kind"], body["amount_minor"], status)
        wait_for_posting(engine, accounts)
        batch = settle(engine, chance, accounts)
        if batch is not None:
            log.info("imported bank file %s", batch)
    except errors.NoSettlementTermsError:
        log.warning("%s has no settlement terms yet; see docs/operations.md", BANK)
    except (OSError, http.client.HTTPException, SQLAlchemyError, errors.LedgerError):
        log.exception("skipping this round; trying again in %s s", INTERVAL_SECONDS)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    engine = make_engine(require_database_url("VERILEDGER_DATABASE_URL"))
    api_url, api_key = (
        require_env("VERILEDGER_DEMO_API_URL"),
        require_env("VERILEDGER_DEMO_API_KEY"),
    )
    accounts = open_accounts(engine)
    chance = random.Random()  # noqa: S311  (synthetic traffic, not security)
    while True:
        one_round(engine, chance, accounts, api_url, api_key)
        time.sleep(INTERVAL_SECONDS)
