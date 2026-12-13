"""Operator commands. The API and the workers never import this module.

    python -m veriledger.ops create-key --client-id acme --scope read --scope transactions:write
    python -m veriledger.ops revoke-key --key-id 0123456789abcdef
    python -m veriledger.ops create-account --code CASH --name Cash --type ASSET --currency INR
    python -m veriledger.ops set-threshold --rule VELOCITY_SPIKE --set min_count=8
    python -m veriledger.ops set-settlement-terms --account DEMO-BANK \
        --fee-account DEMO-BANK-FEES --fee-tolerance-minor 500 --settle-within-days 2 \
        --difference-account DEMO-BANK-DIFFERENCES

Key, threshold and settlement-terms commands need the admin URL (ADR-0005, ADR-0008).
Accounts use the app URL.
"""

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import Engine, func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError

from veriledger.api.auth import SCOPES, new_key
from veriledger.api.models import ApiKey
from veriledger.audit import set_actor
from veriledger.config import ConfigError, require_database_url
from veriledger.db import make_engine
from veriledger.ledger import errors, service
from veriledger.ledger.models import Account, AccountType
from veriledger.ledger.service import domain_errors
from veriledger.reconciliation.models import SettlementTerms
from veriledger.risk.engine import parse_params
from veriledger.risk.models import RiskRuleConfig, RuleCode

ACTOR = "ops-cli"
ADMIN_URL = "VERILEDGER_MIGRATIONS_DATABASE_URL"
APP_URL = "VERILEDGER_DATABASE_URL"


def create_key(admin_engine: Engine, *, client_id: str, scopes: list[str]) -> str:
    """Store a new key's hash and return its token, which cannot be shown again."""
    key = new_key()
    with admin_engine.begin() as conn:
        set_actor(conn, ACTOR)
        conn.execute(
            insert(ApiKey).values(
                id=key.key_id, client_id=client_id, secret_hash=key.secret_hash, scopes=scopes
            )
        )
    return key.token


def revoke_key(admin_engine: Engine, key_id: str) -> bool:
    """False if there is no such key, or it was revoked already."""
    with admin_engine.begin() as conn:
        set_actor(conn, ACTOR)
        revoked = conn.execute(
            update(ApiKey)
            .where(ApiKey.id == key_id, ApiKey.revoked_at.is_(None))
            .values(revoked_at=func.now())
            .returning(ApiKey.id)
        ).first()
    return revoked is not None


def set_thresholds(
    admin_engine: Engine, code: RuleCode, changes: Mapping[str, object]
) -> dict[str, Any]:
    """Change some of a rule's thresholds and keep the rest. ValueError, and nothing
    written, unless the result is a valid set."""
    this_rule = RiskRuleConfig.rule_code == code
    with admin_engine.begin() as conn:
        set_actor(conn, ACTOR)
        current: dict[str, Any] = conn.execute(
            select(RiskRuleConfig.params).where(this_rule).with_for_update()
        ).scalar_one()
        updated = current | dict(changes)
        parse_params(code, updated)
        conn.execute(update(RiskRuleConfig).where(this_rule).values(params=updated))
    return updated


def set_settlement_terms(
    admin_engine: Engine,
    *,
    account: str,
    fee_account: str,
    fee_tolerance_minor: int,
    settle_within_days: int,
    difference_account: str | None = None,
) -> dict[str, Any]:
    """Create or replace an external account's settlement terms; accounts are named by
    code. Without a differences account, no approved decision can post a difference
    (ADR-0009). A change waits for any import or run on the account, which lock the
    terms."""
    with domain_errors(), admin_engine.begin() as conn:
        set_actor(conn, ACTOR)
        named = [account, fee_account] + (
            [] if difference_account is None else [difference_account]
        )
        found = {
            row.code: row
            for row in conn.execute(
                select(Account.code, Account.id, Account.currency).where(Account.code.in_(named))
            )
        }
        if any(code not in found for code in named):
            raise errors.AccountNotFoundError
        terms = {
            "fee_account_id": found[fee_account].id,
            "fee_tolerance_minor": fee_tolerance_minor,
            "settle_within_days": settle_within_days,
            "difference_account_id": (
                None if difference_account is None else found[difference_account].id
            ),
        }
        conn.execute(
            pg_insert(SettlementTerms)
            .values(account_id=found[account].id, currency=found[account].currency, **terms)
            .on_conflict_do_update(index_elements=["account_id"], set_=terms)
        )
    return {
        "account": account,
        "fee_account": fee_account,
        "currency": found[account].currency,
        "fee_tolerance_minor": fee_tolerance_minor,
        "settle_within_days": settle_within_days,
        "difference_account": difference_account,
    }


def _set_settlement_terms(engine: Engine, args: argparse.Namespace) -> int:
    terms = set_settlement_terms(
        engine,
        account=args.account,
        fee_account=args.fee_account,
        fee_tolerance_minor=args.fee_tolerance_minor,
        settle_within_days=args.settle_within_days,
        difference_account=args.difference_account,
    )
    sys.stdout.write(json.dumps(terms) + "\n")
    return 0


def _set_threshold(engine: Engine, args: argparse.Namespace) -> int:
    updated = set_thresholds(engine, RuleCode(args.rule), dict(args.set))
    sys.stdout.write(json.dumps(updated) + "\n")
    return 0


def _assignment(value: str) -> tuple[str, object]:
    name, equals, number = value.partition("=")
    if equals:
        try:
            return name, json.loads(number)
        except json.JSONDecodeError:
            pass
    raise argparse.ArgumentTypeError(f"expected NAME=NUMBER, not {value!r}")


def _create_key(engine: Engine, args: argparse.Namespace) -> int:
    sys.stdout.write(create_key(engine, client_id=args.client_id, scopes=args.scope) + "\n")
    return 0


def _revoke_key(engine: Engine, args: argparse.Namespace) -> int:
    if revoke_key(engine, args.key_id):
        return 0
    sys.stderr.write("no active key has that id\n")
    return 1


def _create_account(engine: Engine, args: argparse.Namespace) -> int:
    account_id = service.open_account(
        engine,
        code=args.code,
        name=args.name,
        account_type=AccountType(args.type),
        currency=args.currency,
        allow_negative=args.allow_negative,
        settles_externally=args.settles_externally,
        actor=ACTOR,
    )
    sys.stdout.write(f"{account_id}\n")
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m veriledger.ops")
    commands = parser.add_subparsers(required=True)

    create = commands.add_parser("create-key", help="create an API key and print it once")
    create.add_argument("--client-id", required=True)
    create.add_argument("--scope", action="append", choices=SCOPES, required=True)
    create.set_defaults(run=_create_key, url=ADMIN_URL)

    revoke = commands.add_parser("revoke-key", help="revoke an API key")
    revoke.add_argument("--key-id", required=True)
    revoke.set_defaults(run=_revoke_key, url=ADMIN_URL)

    threshold = commands.add_parser("set-threshold", help="change a risk rule's thresholds")
    threshold.add_argument("--rule", choices=[c.value for c in RuleCode], required=True)
    threshold.add_argument(
        "--set", type=_assignment, action="append", required=True, metavar="NAME=NUMBER"
    )
    threshold.set_defaults(run=_set_threshold, url=ADMIN_URL)

    account = commands.add_parser("create-account", help="create a ledger account")
    account.add_argument("--code", required=True)
    account.add_argument("--name", required=True)
    account.add_argument("--type", choices=[t.value for t in AccountType], required=True)
    account.add_argument("--currency", required=True)
    account.add_argument("--allow-negative", action="store_true")
    account.add_argument(
        "--settles-externally", action="store_true", help="a balance held at a bank (ADR-0008)"
    )
    account.set_defaults(run=_create_account, url=APP_URL)

    terms = commands.add_parser("set-settlement-terms", help="set how an external account settles")
    terms.add_argument("--account", required=True, metavar="CODE")
    terms.add_argument("--fee-account", required=True, metavar="CODE")
    terms.add_argument("--fee-tolerance-minor", type=int, required=True)
    terms.add_argument("--settle-within-days", type=int, required=True)
    terms.add_argument(
        "--difference-account",
        metavar="CODE",
        help="an EXPENSE account that may go negative, for differences people approve (ADR-0009)",
    )
    terms.set_defaults(run=_set_settlement_terms, url=ADMIN_URL)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        engine = make_engine(require_database_url(args.url))
        try:
            status: int = args.run(engine, args)
        finally:
            engine.dispose()
    except errors.LedgerError as error:
        sys.stderr.write(f"{error.code}: {error.message}\n")
        return 1
    except IntegrityError as error:
        constraint = getattr(getattr(error.orig, "diag", None), "constraint_name", None)
        sys.stderr.write(f"refused by the database: {constraint}\n")
        return 1
    except (ConfigError, ValueError) as error:
        sys.stderr.write(f"{error}\n")
        return 1
    return status


if __name__ == "__main__":
    raise SystemExit(main())
