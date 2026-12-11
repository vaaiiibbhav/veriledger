"""Operator commands. The API and the workers never import this module.

    python -m veriledger.ops create-key --client-id acme --scope read --scope transactions:write
    python -m veriledger.ops revoke-key --key-id 0123456789abcdef
    python -m veriledger.ops create-account --code CASH --name Cash --type ASSET --currency INR

Key commands need the admin URL (ADR-0005). Accounts use the app URL.
"""

import argparse
import sys
from collections.abc import Sequence

from sqlalchemy import Engine, func, insert, update
from sqlalchemy.exc import IntegrityError

from veriledger.api.auth import SCOPES, new_key
from veriledger.api.models import ApiKey
from veriledger.audit import set_actor
from veriledger.config import ConfigError, require_database_url
from veriledger.db import make_engine
from veriledger.ledger import errors, service
from veriledger.ledger.models import AccountType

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

    account = commands.add_parser("create-account", help="create a ledger account")
    account.add_argument("--code", required=True)
    account.add_argument("--name", required=True)
    account.add_argument("--type", choices=[t.value for t in AccountType], required=True)
    account.add_argument("--currency", required=True)
    account.add_argument("--allow-negative", action="store_true")
    account.set_defaults(run=_create_account, url=APP_URL)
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
