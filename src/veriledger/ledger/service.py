"""The posting service. Each call that writes runs one transaction and posts one entry.

The database enforces the ledger rules (see the 0003 migration). This module adds
idempotency and turns database rejections into domain errors. It never checks balances
itself: a check made here could be stale by the time of commit.
"""

import hashlib
import json
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from uuid import UUID, uuid4

from sqlalchemy import Connection, Engine, insert, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError

from veriledger.audit import set_actor
from veriledger.ledger import errors
from veriledger.ledger.models import (
    Account,
    AccountType,
    Direction,
    IdempotencyKey,
    JournalEntry,
    JournalLine,
)
from veriledger.ledger.money import Money

MAX_IDENTIFIER = 255
_OPPOSITE = {Direction.DEBIT: Direction.CREDIT, Direction.CREDIT: Direction.DEBIT}


@dataclass(frozen=True)
class LineSpec:
    account_id: UUID
    direction: Direction
    money: Money

    def __post_init__(self) -> None:
        if self.money.amount_minor <= 0:
            raise ValueError("a line amount must be positive; the direction carries the sign")


def debit(account_id: UUID, money: Money) -> LineSpec:
    return LineSpec(account_id, Direction.DEBIT, money)


def credit(account_id: UUID, money: Money) -> LineSpec:
    return LineSpec(account_id, Direction.CREDIT, money)


@dataclass(frozen=True)
class EntryRequest:
    """What the caller asked for. Its fingerprint tells a replay from a conflict."""

    actor: str
    description: str
    lines: Sequence[LineSpec]
    reverses_entry_id: UUID | None = None

    def fingerprint(self) -> str:
        # Stored in the registry: changing this encoding breaks replays of old requests.
        encoding = json.dumps(
            {
                "actor": self.actor,
                "description": self.description,
                "lines": sorted(
                    [str(x.account_id), x.direction, x.money.amount_minor, x.money.currency]
                    for x in self.lines
                ),
                "reverses": str(self.reverses_entry_id) if self.reverses_entry_id else None,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(encoding.encode()).hexdigest()


@dataclass(frozen=True)
class PostResult:
    entry_id: UUID
    replayed: bool


@contextmanager
def _domain_errors() -> Iterator[None]:
    try:
        yield
    except DBAPIError as error:
        domain_error = errors.from_db_error(error)
        if domain_error is None:
            raise
        raise domain_error from error


def _require_identifiers(**values: str) -> None:
    for name, value in values.items():
        if not value.strip() or len(value) > MAX_IDENTIFIER:
            raise ValueError(f"{name} must be 1 to {MAX_IDENTIFIER} characters and not blank")


def _post(
    engine: Engine, client_id: str, idempotency_key: str, request: EntryRequest
) -> PostResult:
    _require_identifiers(client_id=client_id, idempotency_key=idempotency_key, actor=request.actor)
    fingerprint = request.fingerprint()
    entry_id = uuid4()
    with _domain_errors(), engine.begin() as conn:  # commit runs the deferred ledger checks
        # Claim the key first. A concurrent duplicate waits here until the first
        # request commits (then it replays) or rolls back (then it posts).
        claimed = conn.execute(
            pg_insert(IdempotencyKey)
            .values(
                client_id=client_id,
                key=idempotency_key,
                request_fingerprint=fingerprint,
                entry_id=entry_id,
            )
            .on_conflict_do_nothing(index_elements=["client_id", "key"])
            .returning(IdempotencyKey.entry_id)
        ).first()
        if claimed is None:
            return _replay(conn, client_id, idempotency_key, fingerprint)
        set_actor(conn, request.actor)
        conn.execute(
            insert(JournalEntry).values(
                id=entry_id,
                actor=request.actor,
                description=request.description,
                reverses_entry_id=request.reverses_entry_id,
            )
        )
        if request.lines:  # with no lines, the database rejects the entry at commit
            conn.execute(
                insert(JournalLine).values(
                    [
                        {
                            "entry_id": entry_id,
                            "account_id": line.account_id,
                            "direction": line.direction,
                            "amount_minor": line.money.amount_minor,
                            "currency": line.money.currency,
                        }
                        for line in request.lines
                    ]
                )
            )
    return PostResult(entry_id, replayed=False)


def _replay(conn: Connection, client_id: str, key: str, fingerprint: str) -> PostResult:
    # READ COMMITTED: this new statement sees the row the conflicting request committed.
    stored = conn.execute(
        select(IdempotencyKey.request_fingerprint, IdempotencyKey.entry_id).where(
            IdempotencyKey.client_id == client_id, IdempotencyKey.key == key
        )
    ).one()
    if stored.request_fingerprint != fingerprint:
        raise errors.IdempotencyConflictError
    return PostResult(stored.entry_id, replayed=True)


def post_entry(
    engine: Engine,
    *,
    client_id: str,
    idempotency_key: str,
    actor: str,
    description: str,
    lines: Sequence[LineSpec],
) -> PostResult:
    """Post one entry. Only successful postings consume their idempotency key."""
    request = EntryRequest(actor, description, tuple(lines))
    return _post(engine, client_id, idempotency_key, request)


def reverse_entry(
    engine: Engine,
    *,
    client_id: str,
    idempotency_key: str,
    actor: str,
    entry_id: UUID,
    description: str,
) -> PostResult:
    """Correct an entry by posting its mirror image. History is never edited."""
    # A separate read is safe: committed lines can never change.
    with engine.connect() as conn:
        original = conn.execute(select(JournalLine).where(JournalLine.entry_id == entry_id)).all()
    if not original:
        raise errors.EntryNotFoundError
    mirror = tuple(
        LineSpec(row.account_id, _OPPOSITE[row.direction], Money(row.amount_minor, row.currency))
        for row in original
    )
    request = EntryRequest(actor, description, mirror, reverses_entry_id=entry_id)
    return _post(engine, client_id, idempotency_key, request)


def open_account(
    engine: Engine,
    *,
    code: str,
    name: str,
    account_type: AccountType,
    currency: str,
    allow_negative: bool = False,
) -> UUID:
    _require_identifiers(code=code)
    Money(0, currency)  # validates the currency code
    with _domain_errors(), engine.begin() as conn:
        account_id: UUID = conn.execute(
            insert(Account)
            .values(
                code=code,
                name=name,
                type=account_type,
                currency=currency,
                allow_negative=allow_negative,
            )
            .returning(Account.id)
        ).scalar_one()
    return account_id


def balance(engine: Engine, account_id: UUID) -> Money:
    """The account's balance on its normal side, derived from the journal lines."""
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT balance_minor, currency FROM v_account_balance WHERE account_id = :id"),
            {"id": account_id},
        ).first()
    if row is None:
        raise errors.AccountNotFoundError
    return Money(row.balance_minor, row.currency)
