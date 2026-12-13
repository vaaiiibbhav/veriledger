"""The posting service. Each posting is one entry, in one transaction: its own, or the
caller's through `post_entry_in`.

The database enforces the ledger rules (see the 0003 migration). This module adds
idempotency and turns database rejections into domain errors. It never checks balances
itself: a check made here could be stale by the time of commit.
"""

import hashlib
import json
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from uuid import UUID, uuid4

from sqlalchemy import Connection, Engine, Row, insert, select, text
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


def fingerprint_of(fields: Mapping[str, object]) -> str:
    """A request's canonical hash, which tells a replay from a conflict."""
    # Stored in the registry: changing this encoding breaks replays of old requests.
    encoding = json.dumps(fields, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoding.encode()).hexdigest()


@dataclass(frozen=True)
class EntryRequest:
    """What the caller asked for."""

    actor: str
    description: str
    lines: Sequence[LineSpec]
    reverses_entry_id: UUID | None = None
    transaction_id: UUID | None = None

    def fingerprint(self) -> str:
        fields: dict[str, object] = {
            "actor": self.actor,
            "description": self.description,
            "lines": sorted(
                [str(x.account_id), x.direction, x.money.amount_minor, x.money.currency]
                for x in self.lines
            ),
            "reverses": str(self.reverses_entry_id) if self.reverses_entry_id else None,
        }
        # Added in M2, and only when set, so old hashes still match. A reversal's payment
        # is the original's, which "reverses" already names.
        if self.transaction_id is not None and self.reverses_entry_id is None:
            fields["transaction"] = str(self.transaction_id)
        return fingerprint_of(fields)


@dataclass(frozen=True)
class PostResult:
    entry_id: UUID
    replayed: bool


@contextmanager
def domain_errors() -> Iterator[None]:
    """Turn the database's rule violations into domain errors. The ledger checks run at
    commit, so wrap the whole transaction, not only its statements."""
    try:
        yield
    except DBAPIError as error:
        domain_error = errors.from_db_error(error)
        if domain_error is None:
            raise
        raise domain_error from error


def require_identifiers(**values: str) -> None:
    for name, value in values.items():
        if not value.strip() or len(value) > MAX_IDENTIFIER:
            raise ValueError(f"{name} must be 1 to {MAX_IDENTIFIER} characters and not blank")


def claim_key(
    conn: Connection,
    client_id: str,
    key: str,
    fingerprint: str,
    *,
    entry_id: UUID | None = None,
    payment_id: UUID | None = None,
) -> bool:
    """Claim an idempotency key for one result, before creating it. False if the key is
    taken. A concurrent duplicate waits here until the first request commits (then it
    replays) or rolls back (then it claims the key)."""
    result = {"payment_id": payment_id} if entry_id is None else {"entry_id": entry_id}
    claimed = conn.execute(
        pg_insert(IdempotencyKey)
        .values(client_id=client_id, key=key, request_fingerprint=fingerprint, **result)
        .on_conflict_do_nothing(index_elements=["client_id", "key"])
        .returning(IdempotencyKey.key)
    ).first()
    return claimed is not None


def stored_claim(
    conn: Connection, client_id: str, key: str, fingerprint: str
) -> Row[str, UUID | None, UUID | None]:
    """The result a taken key already has, if the request is the same one."""
    # READ COMMITTED: this new statement sees the row the conflicting request committed.
    stored = conn.execute(
        select(
            IdempotencyKey.request_fingerprint,
            IdempotencyKey.entry_id,
            IdempotencyKey.payment_id,
        ).where(IdempotencyKey.client_id == client_id, IdempotencyKey.key == key)
    ).one()
    if stored.request_fingerprint != fingerprint:
        raise errors.IdempotencyConflictError
    return stored


def _post_on(
    conn: Connection, client_id: str, idempotency_key: str, request: EntryRequest
) -> PostResult:
    fingerprint = request.fingerprint()
    entry_id = uuid4()
    if not claim_key(conn, client_id, idempotency_key, fingerprint, entry_id=entry_id):
        stored = stored_claim(conn, client_id, idempotency_key, fingerprint)
        if stored.entry_id is None:  # a payment's claim: its fingerprint cannot match
            raise errors.IdempotencyConflictError
        return PostResult(stored.entry_id, replayed=True)
    entry = {
        "id": entry_id,
        "actor": request.actor,
        "description": request.description,
        "reverses_entry_id": request.reverses_entry_id,
    }
    if request.transaction_id is not None:
        entry["transaction_id"] = request.transaction_id
    conn.execute(insert(JournalEntry).values(entry))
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


def _post(
    engine: Engine, client_id: str, idempotency_key: str, request: EntryRequest
) -> PostResult:
    require_identifiers(client_id=client_id, idempotency_key=idempotency_key, actor=request.actor)
    with domain_errors(), engine.begin() as conn:  # commit runs the deferred ledger checks
        set_actor(conn, request.actor)
        return _post_on(conn, client_id, idempotency_key, request)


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


def post_entry_in(
    conn: Connection,
    *,
    client_id: str,
    idempotency_key: str,
    actor: str,
    description: str,
    lines: Sequence[LineSpec],
    transaction_id: UUID | None = None,
) -> PostResult:
    """Post one entry as part of the caller's transaction, so that it commits together
    with the caller's other changes. The caller wraps that transaction in
    `domain_errors()` and names itself for the audit log."""
    require_identifiers(client_id=client_id, idempotency_key=idempotency_key, actor=actor)
    request = EntryRequest(actor, description, tuple(lines), transaction_id=transaction_id)
    return _post_on(conn, client_id, idempotency_key, request)


def _reversal(conn: Connection, actor: str, entry_id: UUID, description: str) -> EntryRequest:
    original = conn.execute(select(JournalLine).where(JournalLine.entry_id == entry_id)).all()
    payment = conn.execute(
        select(JournalEntry.transaction_id).where(JournalEntry.id == entry_id)
    ).scalar()
    if not original:
        raise errors.EntryNotFoundError
    mirror = tuple(
        LineSpec(row.account_id, _OPPOSITE[row.direction], Money(row.amount_minor, row.currency))
        for row in original
    )
    # The reversal names the original's payment: the database requires it.
    return EntryRequest(
        actor, description, mirror, reverses_entry_id=entry_id, transaction_id=payment
    )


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
    # A separate read is safe: committed entries and lines can never change.
    with engine.connect() as conn:
        request = _reversal(conn, actor, entry_id, description)
    return _post(engine, client_id, idempotency_key, request)


def reverse_entry_in(
    conn: Connection,
    *,
    client_id: str,
    idempotency_key: str,
    actor: str,
    entry_id: UUID,
    description: str,
) -> PostResult:
    """`reverse_entry` as part of the caller's transaction, as `post_entry_in` is."""
    require_identifiers(client_id=client_id, idempotency_key=idempotency_key, actor=actor)
    return _post_on(conn, client_id, idempotency_key, _reversal(conn, actor, entry_id, description))


def open_account(
    engine: Engine,
    *,
    code: str,
    name: str,
    account_type: AccountType,
    currency: str,
    allow_negative: bool = False,
    settles_externally: bool = False,
    actor: str | None = None,
) -> UUID:
    require_identifiers(code=code)
    Money(0, currency)  # validates the currency code
    with domain_errors(), engine.begin() as conn:
        if actor is not None:
            set_actor(conn, actor)
        account_id: UUID = conn.execute(
            insert(Account)
            .values(
                code=code,
                name=name,
                type=account_type,
                currency=currency,
                allow_negative=allow_negative,
                settles_externally=settles_externally,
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
