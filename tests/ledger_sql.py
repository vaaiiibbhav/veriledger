"""Shared test helpers. The SQL ones bypass the posting service on purpose, to show that
the database itself enforces the ledger rules."""

import time
from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID, uuid4

from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import DBAPIError

from veriledger.ledger.money import Money


@dataclass(frozen=True)
class Line:
    account_id: UUID
    direction: str
    amount_minor: int
    currency: str = "INR"


def debit(account_id: UUID, amount: int, currency: str = "INR") -> Line:
    return Line(account_id, "DEBIT", amount, currency)


def credit(account_id: UUID, amount: int, currency: str = "INR") -> Line:
    return Line(account_id, "CREDIT", amount, currency)


def mirrored(lines: list[Line]) -> list[Line]:
    flip = {"DEBIT": "CREDIT", "CREDIT": "DEBIT"}
    return [Line(x.account_id, flip[x.direction], x.amount_minor, x.currency) for x in lines]


def inr(amount: int) -> Money:
    return Money(amount, "INR")


def open_account(
    conn: Connection,
    *,
    account_type: str = "LIABILITY",
    currency: str = "INR",
    allow_negative: bool = False,
) -> UUID:
    account_id: UUID = conn.execute(
        text(
            "INSERT INTO account (code, name, type, currency, allow_negative) "
            "VALUES (:code, 'Test account', :type, :currency, :allow_negative) RETURNING id"
        ),
        {
            "code": f"T-{uuid4()}",
            "type": account_type,
            "currency": currency,
            "allow_negative": allow_negative,
        },
    ).scalar_one()
    return account_id


def insert_entry(conn: Connection, *, reverses: UUID | None = None, actor: str = "test") -> UUID:
    entry_id = uuid4()
    conn.execute(
        text(
            "INSERT INTO journal_entry (id, description, actor, reverses_entry_id) "
            "VALUES (:id, 'test entry', :actor, :reverses)"
        ),
        {"id": entry_id, "actor": actor, "reverses": reverses},
    )
    return entry_id


def insert_lines(conn: Connection, entry_id: UUID, lines: list[Line]) -> None:
    """All lines in one statement, so an immediate-mode check sees them together."""
    params: dict[str, object] = {"entry_id": entry_id}
    rows = []
    for n, line in enumerate(lines):
        rows.append(f"(:entry_id, :a{n}, :c{n}, :d{n}, :m{n})")
        params |= {
            f"a{n}": line.account_id,
            f"c{n}": line.currency,
            f"d{n}": line.direction,
            f"m{n}": line.amount_minor,
        }
    statement = (
        "INSERT INTO journal_line (entry_id, account_id, currency, direction, amount_minor) "
        "VALUES " + ", ".join(rows)
    )
    conn.execute(text(statement), params)


def post(conn: Connection, lines: list[Line], *, reverses: UUID | None = None) -> UUID:
    entry_id = insert_entry(conn, reverses=reverses)
    if lines:
        insert_lines(conn, entry_id, lines)
    return entry_id


def funded_wallet(conn: Connection, amount: int) -> tuple[UUID, UUID]:
    """A customer wallet holding `amount`, and the cash account that funded it."""
    cash = open_account(conn, account_type="ASSET")
    wallet = open_account(conn)
    post(conn, [debit(cash, amount), credit(wallet, amount)])
    return wallet, cash


def balance(conn: Connection, account_id: UUID) -> int:
    value: int = conn.execute(
        text("SELECT balance_minor FROM v_account_balance WHERE account_id = :id"),
        {"id": account_id},
    ).scalar_one()
    return value


def entries_touching(engine: Engine, account_id: UUID) -> int:
    """How many entries have a line on the account."""
    with engine.connect() as conn:
        count: int = conn.execute(
            text("SELECT count(DISTINCT entry_id) FROM journal_line WHERE account_id = :id"),
            {"id": account_id},
        ).scalar_one()
    return count


def run_checks_now(conn: Connection) -> None:
    """Fire the pending deferred checks without committing."""
    conn.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))


def constraint_of(error: DBAPIError) -> str | None:
    diag = getattr(error.orig, "diag", None)
    name: str | None = getattr(diag, "constraint_name", None)
    return name


def wait_for(condition: Callable[[], bool], seconds: float = 10) -> bool:
    """Poll another session's state, for which there is no event to wait on."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return False


CHECK_DEFINITION = text("SELECT pg_get_functiondef('ledger_check_entry(uuid)'::regprocedure)")


def redefine_check(conn: Connection, fragment: str, replacement: str) -> str:
    """Rewrite one fragment of the ledger check in this connection's transaction and
    return the original definition. In a rolled-back transaction this undoes itself."""
    original: str = conn.execute(CHECK_DEFINITION).scalar_one()
    assert original.count(fragment) == 1, f"expected exactly one {fragment!r}"
    weakened = original.replace(fragment, replacement)
    conn.execution_options(no_parameters=True).exec_driver_sql(weakened)
    return original
