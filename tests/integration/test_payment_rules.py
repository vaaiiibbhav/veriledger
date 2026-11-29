"""The payment rules the database enforces, tested with SQL that bypasses the services.

A payment is AWAITING_SETTLEMENT exactly when a matching journal entry exists; it
leaves ACCEPTED once; and it has at most one original entry (C2).
"""

from uuid import uuid4

import psycopg
import pytest
from ledger_sql import (
    Line,
    Payment,
    constraint_of,
    credit,
    debit,
    insert_entry,
    insert_lines,
    insert_payment,
    mirrored,
    new_payment,
    open_account,
    post,
    run_checks_now,
    set_state,
)
from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import IntegrityError, ProgrammingError


def settle(conn: Connection, payment: Payment, lines: list[Line] | None = None) -> None:
    post(conn, payment.lines if lines is None else lines, payment=payment.id)
    set_state(conn, payment.id, "AWAITING_SETTLEMENT")


def post_and_move(conn: Connection, payment: Payment, state: str) -> None:
    post(conn, payment.lines, payment=payment.id)
    if state != "ACCEPTED":
        set_state(conn, payment.id, state, "INSUFFICIENT_FUNDS")


def add_lines_after_an_early_check(conn: Connection, payment: Payment) -> None:
    """Settle correctly, run the checks early, then add another balanced pair."""
    entry = insert_entry(conn, payment=payment.id)
    insert_lines(conn, entry, payment.lines)
    set_state(conn, payment.id, "AWAITING_SETTLEMENT")
    run_checks_now(conn)
    other = open_account(conn, allow_negative=True)
    insert_lines(conn, entry, [debit(other, 5), credit(payment.credit_account, 5)])


@pytest.fixture
def accepted(app_engine: Engine) -> Payment:
    with app_engine.begin() as conn:
        return new_payment(conn)


def test_a_matching_entry_and_the_new_state_commit_together(
    app_engine: Engine, accepted: Payment
) -> None:
    with app_engine.begin() as conn:
        settle(conn, accepted)


def test_a_payment_cannot_await_settlement_without_an_entry(
    app_engine: Engine, accepted: Payment
) -> None:
    with pytest.raises(IntegrityError) as caught, app_engine.begin() as conn:
        set_state(conn, accepted.id, "AWAITING_SETTLEMENT")
    assert constraint_of(caught.value) == "payment_entry_agreement"


@pytest.mark.parametrize("state", ["ACCEPTED", "REJECTED"])
def test_a_payment_in_any_other_state_cannot_have_an_entry(
    app_engine: Engine, accepted: Payment, state: str
) -> None:
    with pytest.raises(IntegrityError) as caught, app_engine.begin() as conn:
        post_and_move(conn, accepted, state)
    assert constraint_of(caught.value) == "payment_entry_agreement"


def wrong_lines(conn: Connection, payment: Payment, mistake: str) -> list[Line]:
    """Balanced lines that differ from the payment in exactly one way."""
    other = open_account(conn, allow_negative=True)
    a, b, amount = payment.debit_account, payment.credit_account, payment.amount_minor
    return {
        "amount": [debit(a, amount + 1), credit(b, amount + 1)],
        "debit account": [debit(other, amount), credit(b, amount)],
        "credit account": [debit(a, amount), credit(other, amount)],
        "direction": [debit(b, amount), credit(a, amount)],
        "split into four lines": [
            debit(a, amount - 1),
            debit(a, 1),
            credit(b, amount - 1),
            credit(b, 1),
        ],
        "extra pair": [*payment.lines, debit(other, 5), credit(b, 5)],
    }[mistake]


@pytest.mark.parametrize(
    "mistake",
    [
        "amount",
        "debit account",
        "credit account",
        "direction",
        "split into four lines",
        "extra pair",
    ],
)
def test_the_entry_must_move_exactly_the_payment(
    app_engine: Engine, accepted: Payment, mistake: str
) -> None:
    with pytest.raises(IntegrityError) as caught, app_engine.begin() as conn:
        settle(conn, accepted, wrong_lines(conn, accepted, mistake))
    assert constraint_of(caught.value) == "payment_entry_agreement"


def test_lines_added_after_an_early_check_are_checked_again(
    app_engine: Engine, accepted: Payment
) -> None:
    """The `SET CONSTRAINTS ALL IMMEDIATE` bypass: the check runs early and passes,
    then more lines arrive. Each new line must run it again."""
    with pytest.raises(IntegrityError) as caught, app_engine.begin() as conn:
        add_lines_after_an_early_check(conn, accepted)
    assert constraint_of(caught.value) == "payment_entry_agreement"


def test_without_the_line_trigger_the_late_lines_slip_through(
    admin_conn: Connection, accepted: Payment
) -> None:
    admin_conn.execute(text("DROP TRIGGER journal_line_agreement ON journal_line"))
    add_lines_after_an_early_check(admin_conn, accepted)
    run_checks_now(admin_conn)


def test_without_the_payment_trigger_a_payment_settles_with_no_entry(
    admin_conn: Connection, accepted: Payment
) -> None:
    admin_conn.execute(text("DROP TRIGGER payment_transaction_agreement ON payment_transaction"))
    set_state(admin_conn, accepted.id, "AWAITING_SETTLEMENT")
    run_checks_now(admin_conn)


# --- state changes -------------------------------------------------------------------


@pytest.mark.parametrize("state", ["REJECTED", "FAILED"])
def test_an_accepted_payment_can_be_closed_with_a_code(
    app_engine: Engine, accepted: Payment, state: str
) -> None:
    with app_engine.begin() as conn:
        set_state(conn, accepted.id, state, "SOME_CODE")


@pytest.mark.parametrize(
    ("first", "then"),
    [
        ("REJECTED", "ACCEPTED"),
        ("REJECTED", "FAILED"),
        ("REJECTED", "REJECTED"),
        ("FAILED", "REJECTED"),
        ("AWAITING_SETTLEMENT", "FAILED"),
        ("AWAITING_SETTLEMENT", "ACCEPTED"),
    ],
)
def test_a_payment_leaves_accepted_only_once(
    app_engine: Engine, accepted: Payment, first: str, then: str
) -> None:
    with app_engine.begin() as conn:
        if first == "AWAITING_SETTLEMENT":
            settle(conn, accepted)
        else:
            set_state(conn, accepted.id, first, "SOME_CODE")
    code = "SOME_CODE" if then in ("REJECTED", "FAILED") else None
    with pytest.raises(IntegrityError) as caught, app_engine.begin() as conn:
        set_state(conn, accepted.id, then, code)
    assert constraint_of(caught.value) == "payment_transition"


def test_even_the_admin_role_cannot_rewrite_a_payment(
    admin_conn: Connection, accepted: Payment
) -> None:
    with pytest.raises(IntegrityError) as caught:
        admin_conn.execute(
            text(
                "UPDATE payment_transaction SET amount_minor = 1, state = 'FAILED', "
                "error_code = 'X' WHERE id = :id"
            ),
            {"id": accepted.id},
        )
    assert constraint_of(caught.value) == "payment_transition"


def test_without_the_transition_trigger_a_closed_payment_reopens(
    admin_conn: Connection, accepted: Payment
) -> None:
    set_state(admin_conn, accepted.id, "REJECTED", "SOME_CODE")
    run_checks_now(admin_conn)
    admin_conn.execute(text("DROP TRIGGER payment_transaction_transition ON payment_transaction"))
    set_state(admin_conn, accepted.id, "ACCEPTED")
    run_checks_now(admin_conn)


@pytest.mark.parametrize("statement", ["DELETE FROM payment_transaction", "TRUNCATE {} CASCADE"])
def test_even_the_admin_role_cannot_erase_payments(
    admin_conn: Connection, accepted: Payment, statement: str
) -> None:
    with pytest.raises(IntegrityError) as caught:
        admin_conn.execute(text(statement.format("payment_transaction")))
    assert constraint_of(caught.value) == "ledger_immutable"


@pytest.mark.parametrize(
    "statement",
    [
        "DELETE FROM payment_transaction",
        "UPDATE payment_transaction SET amount_minor = 1",
        "INSERT INTO payment_transaction (id, state) VALUES (gen_random_uuid(), 'FAILED')",
    ],
)
def test_the_app_role_can_change_only_state_and_error_code(
    app_engine: Engine, statement: str
) -> None:
    with app_engine.connect() as conn, pytest.raises(ProgrammingError) as caught:
        conn.execute(text(statement))
    assert isinstance(caught.value.orig, psycopg.errors.InsufficientPrivilege)


def test_a_state_change_is_logged_with_before_and_after(
    app_engine: Engine, accepted: Payment
) -> None:
    with app_engine.begin() as conn:
        set_state(conn, accepted.id, "FAILED", "SOME_CODE")
    with app_engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT action, before ->> 'state' AS was, after ->> 'state' AS now "
                "FROM audit_log WHERE table_name = 'payment_transaction' AND row_id = :id "
                "ORDER BY id"
            ),
            {"id": str(accepted.id)},
        ).all()
    assert [tuple(row) for row in rows] == [
        ("INSERT", None, "ACCEPTED"),
        ("UPDATE", "ACCEPTED", "FAILED"),
    ]


# --- one original entry per payment (C2) ---------------------------------------------


def test_a_payment_cannot_have_a_second_original_entry(
    app_engine: Engine, accepted: Payment
) -> None:
    with app_engine.begin() as conn:
        settle(conn, accepted)
    with pytest.raises(IntegrityError) as caught, app_engine.begin() as conn:
        post(conn, accepted.lines, payment=accepted.id)
    assert constraint_of(caught.value) == "ix_journal_entry_transaction_id"


def test_without_the_unique_index_a_payment_is_posted_twice(
    admin_conn: Connection, accepted: Payment
) -> None:
    admin_conn.execute(text("DROP INDEX ix_journal_entry_transaction_id"))
    settle(admin_conn, accepted)
    run_checks_now(admin_conn)
    admin_conn.execute(text("SET CONSTRAINTS ALL DEFERRED"))
    post(admin_conn, accepted.lines, payment=accepted.id)
    run_checks_now(admin_conn)


def test_a_reversal_may_name_the_same_payment(app_engine: Engine, accepted: Payment) -> None:
    with app_engine.begin() as conn:
        original = post(conn, accepted.lines, payment=accepted.id)
        set_state(conn, accepted.id, "AWAITING_SETTLEMENT")
    with app_engine.begin() as conn:
        post(conn, mirrored(accepted.lines), reverses=original, payment=accepted.id)


# --- declared constraints ------------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "constraint"),
    [
        ({"amount_minor": 0}, "ck_payment_transaction_amount_positive"),
        ({"kind": "PAYOUT"}, "ck_payment_transaction_payout_counterparty"),
        ({"client_id": " "}, "ck_payment_transaction_client_id_valid"),
        ({"external_ref": ""}, "ck_payment_transaction_external_ref_valid"),
        ({"external_ref": "x" * 256}, "ck_payment_transaction_external_ref_valid"),
        ({"counterparty_ref": " "}, "ck_payment_transaction_counterparty_ref_valid"),
        ({"description": "d" * 1001}, "ck_payment_transaction_description_valid"),
        ({"actor": " "}, "ck_payment_transaction_actor_not_blank"),
        ({"currency": "USD"}, "fk_payment_transaction_debit_account_id_account"),
        ({"credit_account_id": uuid4()}, "fk_payment_transaction_credit_account_id_account"),
    ],
)
def test_malformed_payments_are_rejected(
    app_engine: Engine, change: dict[str, object], constraint: str
) -> None:
    with pytest.raises(IntegrityError) as caught, app_engine.begin() as conn:
        insert_payment(conn, **change)
    assert constraint_of(caught.value) == constraint


def test_a_payment_needs_two_different_accounts(app_engine: Engine) -> None:
    with app_engine.begin() as conn:
        account = open_account(conn)
    one_account = {"debit_account_id": account, "credit_account_id": account}
    with pytest.raises(IntegrityError) as caught, app_engine.begin() as conn:
        insert_payment(conn, **one_account)
    assert constraint_of(caught.value) == "ck_payment_transaction_distinct_accounts"


def test_a_closed_payment_has_an_error_code_and_an_open_one_has_none(
    app_engine: Engine, accepted: Payment
) -> None:
    with pytest.raises(IntegrityError) as caught, app_engine.begin() as conn:
        set_state(conn, accepted.id, "FAILED")
    assert constraint_of(caught.value) == "ck_payment_transaction_error_matches_state"


def test_an_external_ref_is_unique_per_client(app_engine: Engine) -> None:
    ref = f"ref-{uuid4()}"
    with app_engine.begin() as conn:
        insert_payment(conn, external_ref=ref)
        insert_payment(conn, external_ref=ref, client_id="another-client")
    with pytest.raises(IntegrityError) as caught, app_engine.begin() as conn:
        insert_payment(conn, external_ref=ref)
    assert constraint_of(caught.value) == "uq_payment_transaction_client_id"


# --- the idempotency registry, extended ----------------------------------------------

CLAIM = text(
    "INSERT INTO idempotency_key (client_id, key, request_fingerprint, entry_id, payment_id) "
    "VALUES ('tests', :key, repeat('a', 64), :entry, :payment)"
)


@pytest.mark.parametrize("both", [True, False], ids=["both results", "no result"])
def test_a_claim_names_exactly_one_result(
    app_engine: Engine, accepted: Payment, both: bool
) -> None:
    with app_engine.begin() as conn:
        a, b = open_account(conn, allow_negative=True), open_account(conn, allow_negative=True)
        entry = post(conn, [debit(a, 1), credit(b, 1)])
    claim = {
        "key": str(uuid4()),
        "entry": entry if both else None,
        "payment": accepted.id if both else None,
    }
    with pytest.raises(IntegrityError) as caught, app_engine.begin() as conn:
        conn.execute(CLAIM, claim)
    assert constraint_of(caught.value) == "ck_idempotency_key_one_result"


def test_a_claim_cannot_point_at_a_missing_payment(app_engine: Engine) -> None:
    with pytest.raises(IntegrityError) as caught, app_engine.begin() as conn:
        conn.execute(CLAIM, {"key": str(uuid4()), "entry": None, "payment": uuid4()})
    assert constraint_of(caught.value) == "fk_idempotency_key_payment_id_payment_transaction"
