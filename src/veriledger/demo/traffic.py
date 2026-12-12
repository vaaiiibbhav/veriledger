"""Synthetic traffic for the public demo, run as: python -m veriledger.demo

Every couple of minutes it submits a payment through the real API, as the demo client:
mostly deposits into three wallets and payouts to a handful of vendors, sometimes the
same payout twice (a duplicate flag) or a payout larger than the wallet holds (a
rejection). It opens its accounts on first start, as the app role.

Needs VERILEDGER_DATABASE_URL, VERILEDGER_DEMO_API_URL and VERILEDGER_DEMO_API_KEY (a key
with the transactions:write scope for the demo client).
"""

import http.client
import json
import logging
import random
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from sqlalchemy import Engine, select
from sqlalchemy.exc import SQLAlchemyError

from veriledger.config import require_database_url, require_env
from veriledger.db import make_engine
from veriledger.ledger import errors, service
from veriledger.ledger.models import Account, AccountType

log = logging.getLogger("veriledger.demo")

INTERVAL_SECONDS = 120
WALLETS = ("DEMO-WALLET-A", "DEMO-WALLET-B", "DEMO-WALLET-C")
VENDORS = ("vendor-books", "vendor-cloud", "vendor-coffee", "vendor-rent", "vendor-travel")


@dataclass(frozen=True)
class Accounts:
    cash: UUID
    wallets: dict[str, UUID]


def open_accounts(engine: Engine) -> Accounts:
    """The demo's accounts, opened on first use. Safe to run again."""

    def ensure(code: str, kind: AccountType, allow_negative: bool) -> UUID:
        try:
            return service.open_account(
                engine, code=code, name=code.title().replace("-", " "), account_type=kind,
                currency="INR", allow_negative=allow_negative, actor="demo",
            )  # fmt: skip
        except errors.DuplicateAccountCodeError:
            with engine.connect() as conn:
                found: UUID = conn.execute(
                    select(Account.id).where(Account.code == code)
                ).scalar_one()
                return found

    cash = ensure("DEMO-CASH", AccountType.ASSET, allow_negative=True)
    return Accounts(cash, {w: ensure(w, AccountType.LIABILITY, False) for w in WALLETS})


def next_payments(
    chance: random.Random, accounts: Accounts, balances: dict[str, int]
) -> list[dict[str, Any]]:
    """What to submit this round. Amounts are minor units of INR."""
    wallet = chance.choice(WALLETS)
    roll = chance.random()
    if roll < 0.40 or balances[wallet] < 50_000:
        return [_payment(accounts.cash, accounts.wallets[wallet], chance.randint(5, 50) * 10_000)]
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
        **_payment(accounts.wallets[wallet], accounts.cash, amount),
        "kind": "PAYOUT",
        "counterparty_ref": vendor,
        "description": f"payout to {vendor}",
    }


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
    """Submit this round's payments. If the database or the API fails, skip the round."""
    try:
        balances = {w: service.balance(engine, a).amount_minor for w, a in accounts.wallets.items()}
        for body in next_payments(chance, accounts, balances):
            status = submit(api_url, api_key, body)
            log.info("submitted %s %s: %s", body["kind"], body["amount_minor"], status)
    except (OSError, http.client.HTTPException, SQLAlchemyError):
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
