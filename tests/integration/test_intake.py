"""Submitting a payment: one row per accepted request, replayed safely."""

from uuid import UUID, uuid4

import pytest
from ledger_sql import inr, open_account
from sqlalchemy import Engine, text

from veriledger.intake.models import PaymentKind
from veriledger.intake.service import PaymentRequest, SubmitResult, submit_payment
from veriledger.ledger import errors, service
from veriledger.ledger.money import Money


@pytest.fixture
def accounts(app_engine: Engine) -> tuple[UUID, UUID]:
    with app_engine.begin() as conn:
        return open_account(conn), open_account(conn)


def payment_request(accounts: tuple[UUID, UUID], **changes: object) -> PaymentRequest:
    fields: dict[str, object] = {
        "external_ref": f"ref-{uuid4()}",
        "kind": PaymentKind.PAYMENT,
        "debit_account_id": accounts[0],
        "credit_account_id": accounts[1],
        "money": inr(100),
        "counterparty_ref": None,
        "description": "order 12",
    }
    return PaymentRequest(**(fields | changes))  # type: ignore[arg-type]


def submit(
    engine: Engine, request: PaymentRequest, *, key: str, client_id: str = "tests"
) -> SubmitResult:
    return submit_payment(
        engine,
        client_id=client_id,
        idempotency_key=key,
        actor="api-key:tests",
        request=request,
    )


def count(engine: Engine, sql: str, **params: object) -> int:
    with engine.connect() as conn:
        value: int = conn.execute(text(sql), params).scalar_one()
    return value


BY_REF = "SELECT count(*) FROM payment_transaction WHERE external_ref = :ref"


def test_a_submission_is_stored_as_accepted_and_posts_nothing(
    app_engine: Engine, accounts: tuple[UUID, UUID]
) -> None:
    result = submit(app_engine, payment_request(accounts), key=str(uuid4()))
    assert not result.replayed
    with app_engine.connect() as conn:
        row = conn.execute(
            text("SELECT state, client_id, actor FROM payment_transaction WHERE id = :id"),
            {"id": result.payment_id},
        ).one()
    assert tuple(row) == ("ACCEPTED", "tests", "api-key:tests")
    entries = "SELECT count(*) FROM journal_entry WHERE transaction_id = :id"
    assert count(app_engine, entries, id=result.payment_id) == 0
    audited = (
        "SELECT count(*) FROM audit_log WHERE table_name = 'payment_transaction' "
        "AND row_id = :id AND actor = 'api-key:tests'"
    )
    assert count(app_engine, audited, id=str(result.payment_id)) == 1


def test_the_same_request_again_returns_the_same_payment(
    app_engine: Engine, accounts: tuple[UUID, UUID]
) -> None:
    request, key = payment_request(accounts), str(uuid4())
    first = submit(app_engine, request, key=key)
    again = submit(app_engine, request, key=key)
    assert again == SubmitResult(first.payment_id, replayed=True)
    assert count(app_engine, BY_REF, ref=request.external_ref) == 1


def test_a_reused_key_with_a_different_request_conflicts(
    app_engine: Engine, accounts: tuple[UUID, UUID]
) -> None:
    key = str(uuid4())
    submit(app_engine, payment_request(accounts), key=key)
    with pytest.raises(errors.IdempotencyConflictError):
        submit(app_engine, payment_request(accounts, money=inr(101)), key=key)


def test_a_key_used_for_a_ledger_posting_cannot_submit_a_payment(
    app_engine: Engine, accounts: tuple[UUID, UUID]
) -> None:
    key = str(uuid4())
    with app_engine.begin() as conn:
        a, b = open_account(conn, allow_negative=True), open_account(conn, allow_negative=True)
    service.post_entry(
        app_engine,
        client_id="tests",
        idempotency_key=key,
        actor="tests",
        description="direct",
        lines=[service.debit(a, inr(1)), service.credit(b, inr(1))],
    )
    with pytest.raises(errors.IdempotencyConflictError):
        submit(app_engine, payment_request(accounts), key=key)


def test_an_external_ref_is_accepted_once_for_each_client(
    app_engine: Engine, accounts: tuple[UUID, UUID]
) -> None:
    request = payment_request(accounts)
    submit(app_engine, request, key=str(uuid4()))
    with pytest.raises(errors.DuplicateExternalRefError):
        submit(app_engine, request, key=str(uuid4()))
    submit(app_engine, request, key=str(uuid4()), client_id="another-client")


@pytest.mark.parametrize(
    "changes",
    [{"money": Money(100, "USD")}, {"credit_account_id": uuid4()}],
    ids=["wrong currency", "unknown account"],
)
def test_a_refused_submission_leaves_its_key_free(
    app_engine: Engine, accounts: tuple[UUID, UUID], changes: dict[str, object]
) -> None:
    key = str(uuid4())
    with pytest.raises(errors.AccountCurrencyMismatchError):
        submit(app_engine, payment_request(accounts, **changes), key=key)
    assert not submit(app_engine, payment_request(accounts), key=key).replayed


def test_intake_accepts_a_payment_the_balance_cannot_cover(
    app_engine: Engine, accounts: tuple[UUID, UUID]
) -> None:
    """A balance checked now could be stale by posting time, so the posting decides."""
    submit(app_engine, payment_request(accounts, money=inr(10**12)), key=str(uuid4()))


@pytest.mark.parametrize(("client_id", "key"), [(" ", "k"), ("tests", ""), ("tests", "k" * 256)])
def test_identifiers_are_checked_before_the_database(
    app_engine: Engine, accounts: tuple[UUID, UUID], client_id: str, key: str
) -> None:
    with pytest.raises(ValueError, match="1 to 255"):
        submit(app_engine, payment_request(accounts), key=key, client_id=client_id)
