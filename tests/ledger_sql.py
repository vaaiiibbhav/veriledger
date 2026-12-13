"""Shared test helpers. The SQL ones bypass the posting service on purpose, to show that
the database itself enforces the ledger rules."""

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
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
    settles_externally: bool = False,
) -> UUID:
    columns, values = "", ""
    if settles_externally:  # only then, so the helper also works before revision 0012
        columns, values = ", settles_externally", ", true"
    account_id: UUID = conn.execute(
        text(
            f"INSERT INTO account (code, name, type, currency, allow_negative{columns}) "  # noqa: S608
            f"VALUES (:code, 'Test account', :type, :currency, :allow_negative{values}) "
            "RETURNING id"
        ),
        {
            "code": f"T-{uuid4()}",
            "type": account_type,
            "currency": currency,
            "allow_negative": allow_negative,
        },
    ).scalar_one()
    return account_id


def insert_entry(
    conn: Connection,
    *,
    reverses: UUID | None = None,
    actor: str = "test",
    payment: UUID | None = None,
) -> UUID:
    entry_id = uuid4()
    columns, values = "", ""
    if payment is not None:  # only then, so the helper also works before revision 0008
        columns, values = ", transaction_id", ", :payment"
    conn.execute(
        text(
            f"INSERT INTO journal_entry (id, description, actor, reverses_entry_id{columns}) "  # noqa: S608
            f"VALUES (:id, 'test entry', :actor, :reverses{values})"
        ),
        {"id": entry_id, "actor": actor, "reverses": reverses, "payment": payment},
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


def post(
    conn: Connection,
    lines: list[Line],
    *,
    reverses: UUID | None = None,
    payment: UUID | None = None,
) -> UUID:
    entry_id = insert_entry(conn, reverses=reverses, payment=payment)
    if lines:
        insert_lines(conn, entry_id, lines)
    return entry_id


@dataclass(frozen=True)
class Payment:
    """A committed or pending ACCEPTED payment, and the lines that would settle it."""

    id: UUID
    debit_account: UUID
    credit_account: UUID
    amount_minor: int

    @property
    def lines(self) -> list[Line]:
        return [
            debit(self.debit_account, self.amount_minor),
            credit(self.credit_account, self.amount_minor),
        ]


def insert_payment(conn: Connection, **changes: object) -> UUID:
    """An ACCEPTED payment between two new accounts, unless `changes` says otherwise."""
    row: dict[str, object] = {
        "id": uuid4(),
        "client_id": "tests",
        "external_ref": f"ref-{uuid4()}",
        "kind": "PAYMENT",
        "currency": "INR",
        "amount_minor": 100,
        "counterparty_ref": None,
        "description": "test payment",
        "actor": "tests",
    } | changes
    for side in ("debit_account_id", "credit_account_id"):
        if side not in row:
            row[side] = open_account(conn, allow_negative=True)
    conn.execute(
        text(
            "INSERT INTO payment_transaction (id, client_id, external_ref, kind, "
            "debit_account_id, credit_account_id, currency, amount_minor, counterparty_ref, "
            "description, actor) VALUES (:id, :client_id, :external_ref, :kind, "
            ":debit_account_id, :credit_account_id, :currency, :amount_minor, "
            ":counterparty_ref, :description, :actor)"
        ),
        row,
    )
    payment_id = row["id"]
    assert isinstance(payment_id, UUID)
    return payment_id


def new_payment(conn: Connection, amount: int = 100) -> Payment:
    debit_account = open_account(conn, allow_negative=True)
    credit_account = open_account(conn, allow_negative=True)
    payment_id = insert_payment(
        conn,
        debit_account_id=debit_account,
        credit_account_id=credit_account,
        amount_minor=amount,
    )
    return Payment(payment_id, debit_account, credit_account, amount)


def set_state(conn: Connection, payment_id: UUID, state: str, error: str | None = None) -> None:
    conn.execute(
        text("UPDATE payment_transaction SET state = :state, error_code = :error WHERE id = :id"),
        {"id": payment_id, "state": state, "error": error},
    )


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


DEFINITION = text("SELECT pg_get_functiondef(CAST(:function AS regprocedure))")


def redefine_check(
    conn: Connection,
    fragment: str,
    replacement: str,
    function: str = "ledger_check_entry(uuid)",
) -> str:
    """Rewrite one fragment of a check function (the ledger check unless named) in this
    connection's transaction and return the original definition. In a rolled-back
    transaction this undoes itself."""
    original: str = conn.execute(DEFINITION, {"function": function}).scalar_one()
    assert original.count(fragment) == 1, f"expected exactly one {fragment!r}"
    weakened = original.replace(fragment, replacement)
    conn.execution_options(no_parameters=True).exec_driver_sql(weakened)
    return original


@contextmanager
def check_function_without(
    admin_engine: Engine,
    fragment: str,
    replacement: str,
    function: str = "ledger_check_entry(uuid)",
) -> Iterator[None]:
    """Commit a weakened check function, so other sessions use it; restore it afterwards."""
    with admin_engine.begin() as conn:
        original = redefine_check(conn, fragment, replacement, function)
    try:
        yield
    finally:
        with admin_engine.begin() as conn:
            conn.execution_options(no_parameters=True).exec_driver_sql(original)
            restored = conn.execute(DEFINITION, {"function": function}).scalar_one()
            assert restored == original
