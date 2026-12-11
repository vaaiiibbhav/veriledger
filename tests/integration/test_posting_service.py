from uuid import UUID, uuid4

import pytest
from ledger_sql import entries_touching, inr, new_payment, set_state
from sqlalchemy import Connection, Engine, text

from veriledger.ledger import errors, service
from veriledger.ledger.models import AccountType
from veriledger.ledger.money import MAX_AMOUNT_MINOR, Money
from veriledger.ledger.service import LineSpec, PostResult, credit, debit


def new_account(
    engine: Engine,
    account_type: AccountType = AccountType.LIABILITY,
    *,
    allow_negative: bool = False,
) -> UUID:
    return service.open_account(
        engine,
        code=f"S-{uuid4()}",
        name="Service test",
        account_type=account_type,
        currency="INR",
        allow_negative=allow_negative,
    )


def post(
    engine: Engine,
    *lines: LineSpec,
    key: str | None = None,
    client_id: str = "tests",
    description: str = "payment",
) -> PostResult:
    return service.post_entry(
        engine,
        client_id=client_id,
        idempotency_key=key or str(uuid4()),
        actor="tests",
        description=description,
        lines=lines,
    )


def reverse(engine: Engine, entry_id: UUID, *, key: str | None = None) -> PostResult:
    return service.reverse_entry(
        engine,
        client_id="tests",
        idempotency_key=key or str(uuid4()),
        actor="tests",
        entry_id=entry_id,
        description="reversal",
    )


@pytest.fixture
def funded(app_engine: Engine) -> tuple[UUID, UUID]:
    """A wallet holding 100 and an empty second wallet."""
    cash = new_account(app_engine, AccountType.ASSET)
    wallet, sink = new_account(app_engine), new_account(app_engine)
    post(app_engine, debit(cash, inr(100)), credit(wallet, inr(100)))
    return wallet, sink


def test_posting_moves_balances(app_engine: Engine, funded: tuple[UUID, UUID]) -> None:
    wallet, sink = funded
    result = post(app_engine, debit(wallet, inr(40)), credit(sink, inr(40)))
    assert result.replayed is False
    assert service.balance(app_engine, wallet) == inr(60)
    assert service.balance(app_engine, sink) == inr(40)


def test_the_same_request_is_replayed_not_posted_twice(
    app_engine: Engine, funded: tuple[UUID, UUID]
) -> None:
    wallet, sink = funded
    lines = (debit(wallet, inr(40)), credit(sink, inr(40)))
    first = post(app_engine, *lines, key="replay-" + str(wallet))
    again = post(app_engine, *lines[::-1], key="replay-" + str(wallet))
    assert again == PostResult(first.entry_id, replayed=True)
    assert entries_touching(app_engine, sink) == 1
    assert service.balance(app_engine, wallet) == inr(60)


def test_reusing_a_key_for_a_different_request_is_refused(
    app_engine: Engine, funded: tuple[UUID, UUID]
) -> None:
    wallet, sink = funded
    key = str(uuid4())
    post(app_engine, debit(wallet, inr(40)), credit(sink, inr(40)), key=key)
    with pytest.raises(errors.IdempotencyConflictError):
        post(app_engine, debit(wallet, inr(41)), credit(sink, inr(41)), key=key)
    assert service.balance(app_engine, wallet) == inr(60)


def test_keys_are_scoped_to_the_client(app_engine: Engine, funded: tuple[UUID, UUID]) -> None:
    wallet, sink = funded
    lines = (debit(wallet, inr(10)), credit(sink, inr(10)))
    key = str(uuid4())
    one = post(app_engine, *lines, key=key, client_id="client-a")
    two = post(app_engine, *lines, key=key, client_id="client-b")
    assert (two.replayed, two.entry_id != one.entry_id) == (False, True)


def test_a_failed_posting_does_not_use_up_its_key(
    app_engine: Engine, funded: tuple[UUID, UUID]
) -> None:
    wallet, sink = funded
    key = str(uuid4())
    lines = (debit(wallet, inr(150)), credit(sink, inr(150)))
    with pytest.raises(errors.InsufficientFundsError):
        post(app_engine, *lines, key=key)
    assert entries_touching(app_engine, sink) == 0

    cash = new_account(app_engine, AccountType.ASSET)
    post(app_engine, debit(cash, inr(50)), credit(wallet, inr(50)))
    assert post(app_engine, *lines, key=key).replayed is False
    assert service.balance(app_engine, wallet) == inr(0)


@pytest.mark.parametrize(
    ("shape", "expected"),
    [
        ("unbalanced", errors.UnbalancedEntryError),
        ("empty", errors.EntryTooShortError),
        ("one-line", errors.EntryTooShortError),
        ("wrong-currency", errors.AccountCurrencyMismatchError),
        ("too-large", errors.AmountTooLargeError),
    ],
)
def test_rule_violations_surface_as_domain_errors(
    app_engine: Engine,
    funded: tuple[UUID, UUID],
    shape: str,
    expected: type[errors.LedgerError],
) -> None:
    wallet, sink = funded
    usd = Money(1, "USD")
    lines = {
        "unbalanced": (debit(wallet, inr(2)), credit(sink, inr(1))),
        "empty": (),
        "one-line": (debit(wallet, inr(1)),),
        "wrong-currency": (debit(wallet, usd), credit(sink, usd)),
        "too-large": (
            debit(sink, inr(MAX_AMOUNT_MINOR + 1)),
            credit(wallet, inr(MAX_AMOUNT_MINOR + 1)),
        ),
    }[shape]
    with pytest.raises(expected):
        post(app_engine, *lines)
    assert service.balance(app_engine, wallet) == inr(100)


@pytest.mark.parametrize("field", ["client_id", "idempotency_key", "actor"])
@pytest.mark.parametrize("value", ["", "   ", "x" * 256])
def test_blank_or_oversized_identifiers_are_refused(
    app_engine: Engine, funded: tuple[UUID, UUID], field: str, value: str
) -> None:
    wallet, sink = funded
    arguments = {"client_id": "tests", "idempotency_key": str(uuid4()), "actor": "tests"}
    arguments[field] = value
    with pytest.raises(ValueError, match=field):
        service.post_entry(
            app_engine,
            description="x",
            lines=(debit(wallet, inr(1)), credit(sink, inr(1))),
            **arguments,
        )


def test_reversal_nets_to_zero_and_can_be_replayed(
    app_engine: Engine, funded: tuple[UUID, UUID]
) -> None:
    wallet, sink = funded
    original = post(app_engine, debit(wallet, inr(40)), credit(sink, inr(40)))
    key = str(uuid4())
    first = reverse(app_engine, original.entry_id, key=key)
    again = reverse(app_engine, original.entry_id, key=key)
    assert again == PostResult(first.entry_id, replayed=True)
    assert (service.balance(app_engine, wallet), service.balance(app_engine, sink)) == (
        inr(100),
        inr(0),
    )


def test_second_reversal_and_reversal_of_a_reversal_are_refused(
    app_engine: Engine, funded: tuple[UUID, UUID]
) -> None:
    wallet, sink = funded
    original = post(app_engine, debit(wallet, inr(40)), credit(sink, inr(40)))
    reversal = reverse(app_engine, original.entry_id)
    with pytest.raises(errors.AlreadyReversedError):
        reverse(app_engine, original.entry_id)
    with pytest.raises(errors.InvalidReversalError):
        reverse(app_engine, reversal.entry_id)


def test_a_reversal_cannot_overdraw(app_engine: Engine, funded: tuple[UUID, UUID]) -> None:
    wallet, sink = funded
    original = post(app_engine, debit(wallet, inr(40)), credit(sink, inr(40)))
    other = new_account(app_engine)
    post(app_engine, debit(sink, inr(40)), credit(other, inr(40)))  # the money moved on
    with pytest.raises(errors.InsufficientFundsError):
        reverse(app_engine, original.entry_id)


def test_reversing_an_unknown_entry_is_refused(app_engine: Engine) -> None:
    with pytest.raises(errors.EntryNotFoundError):
        reverse(app_engine, uuid4())


def test_account_errors(app_engine: Engine) -> None:
    code = f"S-{uuid4()}"
    arguments = {"name": "x", "account_type": AccountType.ASSET, "currency": "INR"}
    service.open_account(app_engine, code=code, **arguments)  # type: ignore[arg-type]
    with pytest.raises(errors.DuplicateAccountCodeError):
        service.open_account(app_engine, code=code, **arguments)  # type: ignore[arg-type]
    with pytest.raises(errors.AccountNotFoundError):
        service.balance(app_engine, uuid4())
    with pytest.raises(ValueError, match="currency"):
        service.open_account(
            app_engine,
            code=f"S-{uuid4()}",
            **(arguments | {"currency": "inr"}),  # type: ignore[arg-type]
        )


def post_in(conn: Connection, *lines: LineSpec, payment: UUID | None = None) -> PostResult:
    return service.post_entry_in(
        conn,
        client_id="tests",
        idempotency_key=str(uuid4()),
        actor="tests",
        description="inside the caller's transaction",
        lines=lines,
        transaction_id=payment,
    )


def test_posting_on_the_callers_connection_commits_with_the_caller(
    app_engine: Engine, funded: tuple[UUID, UUID]
) -> None:
    wallet, sink = funded
    with app_engine.connect() as conn:
        post_in(conn, debit(wallet, inr(40)), credit(sink, inr(40)))
        assert service.balance(app_engine, wallet) == inr(100)  # not committed yet
        conn.commit()
    assert service.balance(app_engine, wallet) == inr(60)


def test_a_rolled_back_caller_takes_the_posting_with_it(
    app_engine: Engine, funded: tuple[UUID, UUID]
) -> None:
    wallet, sink = funded
    with app_engine.connect() as conn:
        post_in(conn, debit(wallet, inr(40)), credit(sink, inr(40)))
        conn.rollback()
    assert service.balance(app_engine, wallet) == inr(100)
    assert entries_touching(app_engine, sink) == 0


def test_the_callers_commit_reports_ledger_rules_as_domain_errors(
    app_engine: Engine, funded: tuple[UUID, UUID]
) -> None:
    wallet, sink = funded
    with (
        pytest.raises(errors.InsufficientFundsError),
        service.domain_errors(),
        app_engine.begin() as conn,
    ):
        post_in(conn, debit(wallet, inr(150)), credit(sink, inr(150)))


def test_a_posting_can_settle_a_payment(app_engine: Engine) -> None:
    with app_engine.begin() as conn:
        payment = new_payment(conn)
    with app_engine.begin() as conn:
        posted = post_in(
            conn,
            debit(payment.debit_account, inr(100)),
            credit(payment.credit_account, inr(100)),
            payment=payment.id,
        )
        set_state(conn, payment.id, "AWAITING_SETTLEMENT")
    with app_engine.connect() as conn:
        stored = conn.execute(
            text("SELECT transaction_id FROM journal_entry WHERE id = :id"),
            {"id": posted.entry_id},
        ).scalar_one()
    assert stored == payment.id


def test_a_posting_at_another_isolation_level_is_refused(
    app_engine: Engine, funded: tuple[UUID, UUID]
) -> None:
    wallet, sink = funded
    repeatable = app_engine.execution_options(isolation_level="REPEATABLE READ")
    with pytest.raises(errors.UnsupportedIsolationLevelError):
        post(repeatable, debit(wallet, inr(1)), credit(sink, inr(1)))
    assert service.balance(app_engine, wallet) == inr(100)
