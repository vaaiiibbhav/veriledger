"""The settlement rules the database enforces (ADR-0008), tested with SQL that bypasses
the services. Each rule has a test that removes its protection, in a rolled-back
transaction, and shows the violation going through."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from uuid import UUID

import pytest
from ledger_sql import (
    Payment,
    constraint_of,
    credit,
    debit,
    insert_entry,
    insert_lines,
    new_payment,
    open_account,
    post,
    run_checks_now,
    set_state,
)
from settlement_sql import (
    VALUE_DATE,
    Bank,
    Row,
    add_line,
    awaiting,
    bank_payment,
    finish_run,
    insert_batch,
    insert_exception,
    insert_match,
    open_bank,
    row_for,
    settle_exactly,
)
from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import DBAPIError


@contextmanager
def refused(constraint: str) -> Iterator[None]:
    with pytest.raises(DBAPIError) as caught:
        yield
    assert constraint_of(caught.value) == constraint


def fee_entry(conn: Connection, bank: Bank, fee: int) -> UUID:
    return post(conn, [debit(bank.fee_account, fee), credit(bank.account, fee)])


# --- which accounts and payments settle externally -----------------------------------


def test_only_an_asset_account_can_settle_externally(app_engine: Engine) -> None:
    with refused("ck_account_external_is_asset"), app_engine.begin() as conn:
        open_account(conn, account_type="LIABILITY", settles_externally=True)


def test_without_the_check_a_liability_settles_externally(admin_conn: Connection) -> None:
    admin_conn.execute(text("ALTER TABLE account DROP CONSTRAINT ck_account_external_is_asset"))
    open_account(admin_conn, account_type="LIABILITY", settles_externally=True)


@pytest.mark.parametrize("wrong", ["internal account", "fee account not an expense"])
def test_terms_need_an_external_account_and_an_expense_fee_account(
    admin_conn: Connection, wrong: str
) -> None:
    account = open_account(
        admin_conn,
        account_type="ASSET",
        allow_negative=True,
        settles_externally=wrong != "internal account",
    )
    fee = open_account(
        admin_conn, account_type="EXPENSE" if wrong == "internal account" else "LIABILITY"
    )
    with refused("settlement_terms_accounts"):
        admin_conn.execute(
            text("INSERT INTO settlement_terms VALUES (:account, 'INR', :fee, 0, 1)"),
            {"account": account, "fee": fee},
        )


def test_without_the_trigger_terms_can_name_an_internal_account(admin_conn: Connection) -> None:
    admin_conn.execute(text("DROP TRIGGER settlement_terms_accounts ON settlement_terms"))
    account = open_account(admin_conn, account_type="ASSET")
    fee = open_account(admin_conn, account_type="EXPENSE")
    admin_conn.execute(
        text("INSERT INTO settlement_terms VALUES (:account, 'INR', :fee, 0, 1)"),
        {"account": account, "fee": fee},
    )


def test_a_posted_bank_payment_awaits_settlement(app_engine: Engine, bank: Bank) -> None:
    with app_engine.begin() as conn:
        awaiting(conn, bank)


def test_a_posted_bank_payment_cannot_be_settled_without_a_match(
    app_engine: Engine, bank: Bank
) -> None:
    with refused("payment_settlement_agreement"), app_engine.begin() as conn:
        payment = bank_payment(conn, bank)
        post(conn, payment.lines, payment=payment.id)
        set_state(conn, payment.id, "SETTLED")


def test_an_internal_payment_cannot_await_settlement(app_engine: Engine) -> None:
    with refused("payment_settlement_agreement"), app_engine.begin() as conn:
        payment = new_payment(conn)
        post(conn, payment.lines, payment=payment.id)
        set_state(conn, payment.id, "AWAITING_SETTLEMENT")


def test_without_the_payment_trigger_a_bank_payment_settles_unmatched(
    admin_conn: Connection, bank: Bank
) -> None:
    payment = awaiting(admin_conn, bank)
    run_checks_now(admin_conn)  # the posting's own checks, before the trigger goes
    admin_conn.execute(text("SET CONSTRAINTS ALL DEFERRED"))
    admin_conn.execute(text("DROP TRIGGER payment_transaction_agreement ON payment_transaction"))
    set_state(admin_conn, payment.id, "SETTLED")
    run_checks_now(admin_conn)


@pytest.mark.parametrize(
    ("first", "then"),
    [
        ("SETTLED", "AWAITING_SETTLEMENT"),
        ("SETTLED", "MISMATCHED"),
        ("SETTLED", "RETURNED"),
        ("MISMATCHED", "AWAITING_SETTLEMENT"),
        ("MISMATCHED", "RETURNED"),
        ("AWAITING_SETTLEMENT", "ACCEPTED"),
        ("AWAITING_SETTLEMENT", "REJECTED"),
    ],
)
def test_settlement_states_only_move_forward(
    app_engine: Engine, bank: Bank, first: str, then: str
) -> None:
    with app_engine.begin() as conn:
        payment = awaiting(conn, bank)
    with app_engine.begin() as conn:
        if first == "SETTLED":
            settle_exactly(conn, bank, payment)
        elif first == "MISMATCHED":
            batch, (line,) = insert_batch(conn, bank, [row_for(payment, amount=999)])
            insert_exception(conn, "AMOUNT_MISMATCH", batch, line_id=line, payment_id=payment.id)
            set_state(conn, payment.id, "MISMATCHED")
            finish_run(conn, batch)
    code = "SOME_CODE" if then == "REJECTED" else None
    with refused("payment_transition"), app_engine.begin() as conn:
        set_state(conn, payment.id, then, code)


def test_an_accepted_payment_cannot_be_mismatched(app_engine: Engine, bank: Bank) -> None:
    with refused("payment_transition"), app_engine.begin() as conn:
        payment = bank_payment(conn, bank)
        set_state(conn, payment.id, "MISMATCHED")


# --- batches -------------------------------------------------------------------------


def test_a_batch_cannot_be_dated_before_one_already_imported(
    app_engine: Engine, bank: Bank
) -> None:
    with app_engine.begin() as conn:
        insert_batch(conn, bank, [], value_date=VALUE_DATE)
    with app_engine.begin() as conn:
        insert_batch(conn, bank, [], value_date=VALUE_DATE)  # the same date is fine
    with refused("settlement_batch_order"), app_engine.begin() as conn:
        insert_batch(conn, bank, [], value_date=VALUE_DATE - timedelta(days=1))


def test_without_the_trigger_an_earlier_batch_is_accepted(
    admin_conn: Connection, bank: Bank
) -> None:
    insert_batch(admin_conn, bank, [], value_date=VALUE_DATE)
    admin_conn.execute(text("DROP TRIGGER settlement_batch_order ON settlement_batch"))
    insert_batch(admin_conn, bank, [], value_date=VALUE_DATE - timedelta(days=1))


def test_a_batch_reference_is_used_once_per_account(app_engine: Engine, bank: Bank) -> None:
    with refused("uq_settlement_batch_account_id"), app_engine.begin() as conn:
        insert_batch(conn, bank, [], batch_ref="same")
        insert_batch(conn, bank, [], batch_ref="same")


def test_without_the_constraint_two_batches_share_a_reference(
    admin_conn: Connection, bank: Bank
) -> None:
    admin_conn.execute(
        text("ALTER TABLE settlement_batch DROP CONSTRAINT uq_settlement_batch_account_id")
    )
    insert_batch(admin_conn, bank, [], batch_ref="same")
    insert_batch(admin_conn, bank, [], batch_ref="same")


def test_a_batch_needs_settlement_terms(app_engine: Engine) -> None:
    with refused("fk_settlement_batch_account_id_settlement_terms"), app_engine.begin() as conn:
        account = open_account(conn, account_type="ASSET", settles_externally=True)
        insert_batch(conn, Bank(account, account), [])


@pytest.mark.parametrize(("count", "net"), [(2, None), (None, 99)])
def test_a_batch_must_hold_the_lines_and_total_it_states(
    app_engine: Engine, bank: Bank, count: int | None, net: int | None
) -> None:
    with refused("settlement_batch_totals"), app_engine.begin() as conn:
        insert_batch(conn, bank, [Row("b-1", "IN", 100)], line_count=count, net_minor=net)


def test_without_the_check_a_batch_misstates_its_total(admin_conn: Connection, bank: Bank) -> None:
    admin_conn.execute(text("DROP TRIGGER settlement_batch_totals ON settlement_batch"))
    insert_batch(admin_conn, bank, [Row("b-1", "IN", 100)], net_minor=99)
    run_checks_now(admin_conn)


def test_lines_cannot_join_a_batch_later(app_engine: Engine, bank: Bank) -> None:
    with app_engine.begin() as conn:
        batch, _ = insert_batch(conn, bank, [Row("b-1", "IN", 100)], line_count=1)
    with refused("settlement_batch_sealed"), app_engine.begin() as conn:
        add_line(conn, batch, 2, Row("b-2", "OUT", 100))


def test_a_line_cannot_number_past_the_batch_count(app_engine: Engine, bank: Bank) -> None:
    """With unique numbers, no line can follow a totals check that has passed."""
    with refused("settlement_batch_sealed"), app_engine.begin() as conn:
        batch, _ = insert_batch(conn, bank, [Row("b-1", "IN", 100)])
        run_checks_now(conn)
        add_line(conn, batch, 2, Row("b-2", "OUT", 100))


def test_without_the_trigger_a_line_joins_a_finished_batch(
    app_engine: Engine, admin_conn: Connection, bank: Bank
) -> None:
    with app_engine.begin() as conn:
        batch, _ = insert_batch(conn, bank, [Row("b-1", "IN", 100)])
    admin_conn.execute(text("DROP TRIGGER settlement_line_sealed ON settlement_line"))
    add_line(admin_conn, batch, 2, Row("b-2", "OUT", 100))
    run_checks_now(admin_conn)


def test_a_line_reference_appears_once_in_a_batch(app_engine: Engine, bank: Bank) -> None:
    with refused("uq_settlement_line_bank_ref"), app_engine.begin() as conn:
        insert_batch(conn, bank, [Row("b-1", "IN", 100), Row("b-1", "OUT", 5)])


def test_importing_a_batch_queues_its_reconciliation(app_engine: Engine, bank: Bank) -> None:
    with app_engine.begin() as conn:
        batch, _ = insert_batch(conn, bank, [])
        topic = conn.execute(
            text("SELECT topic FROM outbox_events WHERE aggregate_id = :id"), {"id": batch}
        ).scalar_one()
    assert topic == "settlement.received"


def test_the_account_lock_refuses_any_isolation_but_read_committed(
    app_engine: Engine, bank: Bank
) -> None:
    with refused("settlement_isolation_level"), app_engine.connect() as conn:
        conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        conn.execute(text("SELECT settlement_lock_account(:id)"), {"id": bank.account})


# --- matches (I6 and agreement) --------------------------------------------------------


def test_a_line_is_matched_only_once(app_engine: Engine, bank: Bank) -> None:
    with app_engine.begin() as conn:
        one, two = awaiting(conn, bank), awaiting(conn, bank)
    with refused("uq_settlement_match_settlement_line_id"), app_engine.begin() as conn:
        _, (line,) = insert_batch(conn, bank, [row_for(one)])
        insert_match(conn, line, one.id)
        insert_match(conn, line, two.id, method="UNREFERENCED")


def matched_twice(conn: Connection, bank: Bank) -> None:
    one = awaiting(conn, bank)
    two = awaiting(conn, bank)
    _, (line,) = insert_batch(conn, bank, [row_for(one)])
    insert_match(conn, line, one.id)
    insert_match(conn, line, two.id, method="UNREFERENCED")
    set_state(conn, one.id, "SETTLED")
    set_state(conn, two.id, "SETTLED")


def test_without_the_unique_index_the_outcome_check_still_refuses_a_second_match(
    admin_conn: Connection, bank: Bank
) -> None:
    admin_conn.execute(
        text("ALTER TABLE settlement_match DROP CONSTRAINT uq_settlement_match_settlement_line_id")
    )
    matched_twice(admin_conn, bank)
    with refused("settlement_line_outcome"):
        run_checks_now(admin_conn)


def test_without_the_index_and_the_outcome_check_a_line_settles_two_payments(
    admin_conn: Connection, bank: Bank
) -> None:
    admin_conn.execute(
        text("ALTER TABLE settlement_match DROP CONSTRAINT uq_settlement_match_settlement_line_id")
    )
    admin_conn.execute(text("DROP TRIGGER settlement_match_outcome ON settlement_match"))
    matched_twice(admin_conn, bank)
    run_checks_now(admin_conn)


def settled_twice(conn: Connection, bank: Bank) -> None:
    payment = awaiting(conn, bank)
    _, lines = insert_batch(conn, bank, [row_for(payment), row_for(payment)])
    insert_match(conn, lines[0], payment.id)
    insert_match(conn, lines[1], payment.id)
    set_state(conn, payment.id, "SETTLED")


def test_a_payment_is_settled_only_once(app_engine: Engine, bank: Bank) -> None:
    with refused("uq_settlement_match_payment_id"), app_engine.begin() as conn:
        settled_twice(conn, bank)


def test_without_the_unique_index_a_payment_is_settled_twice(
    admin_conn: Connection, bank: Bank
) -> None:
    admin_conn.execute(
        text("ALTER TABLE settlement_match DROP CONSTRAINT uq_settlement_match_payment_id")
    )
    settled_twice(admin_conn, bank)
    run_checks_now(admin_conn)


def test_an_exact_match_settles(app_engine: Engine, bank: Bank) -> None:
    with app_engine.begin() as conn:
        payment = awaiting(conn, bank, "OUT")
    with app_engine.begin() as conn:
        settle_exactly(conn, bank, payment, "OUT")


@pytest.mark.parametrize("direction", ["IN", "OUT"])
def test_a_fee_within_tolerance_settles_with_its_fee_entry(
    app_engine: Engine, bank: Bank, direction: str
) -> None:
    """IN: the bank passes on less than was paid. OUT: it takes more than was sent."""
    with app_engine.begin() as conn:
        payment = awaiting(conn, bank, direction, amount=1_000)
    line_amount = 980 if direction == "IN" else 1_020
    with app_engine.begin() as conn:
        batch, (line,) = insert_batch(conn, bank, [row_for(payment, direction, line_amount)])
        entry = fee_entry(conn, bank, 20)
        insert_match(conn, line, payment.id, method="FEE", fee=20, fee_entry=entry)
        set_state(conn, payment.id, "SETTLED")
        finish_run(conn, batch)


def bad_match(conn: Connection, bank: Bank, mistake: str) -> None:
    """A match that differs from its payment in exactly one way."""
    direction = "OUT" if mistake == "direction" else "IN"
    payment = awaiting(conn, bank, amount=1_000)
    other_bank = Bank(
        open_account(conn, account_type="ASSET", allow_negative=True, settles_externally=True),
        bank.fee_account,
    )
    row = {
        "direction": row_for(payment, direction),
        "amount": row_for(payment, amount=999),
        "reference": Row("b-x", "IN", 1_000, "not-the-payment"),
        "fee over tolerance": row_for(payment, amount=400),
        "fee in our favour": row_for(payment, amount=1_020),
        "fee entry amount": row_for(payment, amount=980),
        "fee entry account": row_for(payment, amount=980),
    }[mistake]
    _, (line,) = insert_batch(conn, bank, [row])
    fee, entry = 0, None
    if mistake == "fee over tolerance":
        fee, entry = 600, fee_entry(conn, bank, 600)
    elif mistake == "fee entry amount":
        fee, entry = 20, fee_entry(conn, bank, 21)
    elif mistake == "fee entry account":
        fee, entry = 20, fee_entry(conn, other_bank, 20)
    method = "FEE" if fee else "EXACT"
    insert_match(conn, line, payment.id, method=method, fee=fee, fee_entry=entry)
    set_state(conn, payment.id, "SETTLED")


MISTAKES = [
    "direction",
    "amount",
    "reference",
    "fee over tolerance",
    "fee in our favour",
    "fee entry amount",
    "fee entry account",
]


@pytest.mark.parametrize("mistake", MISTAKES)
def test_a_match_must_agree_with_its_payment(
    admin_engine: Engine, app_engine: Engine, bank: Bank, mistake: str
) -> None:
    engine = admin_engine if mistake == "fee entry account" else app_engine  # opens a bank
    with refused("settlement_match_agreement"), engine.begin() as conn:
        bad_match(conn, bank, mistake)


def test_without_the_check_a_match_can_disagree_with_its_payment(
    admin_conn: Connection, bank: Bank
) -> None:
    admin_conn.execute(text("DROP TRIGGER settlement_match_agreement ON settlement_match"))
    bad_match(admin_conn, bank, "amount")
    run_checks_now(admin_conn)


def lines_after_an_early_check(conn: Connection, bank: Bank) -> None:
    """A correct fee match, checked early; then the fee entry gains another pair."""
    payment = awaiting(conn, bank, amount=1_000)
    _, (line,) = insert_batch(conn, bank, [row_for(payment, amount=980)])
    entry = insert_entry(conn)
    insert_lines(conn, entry, [debit(bank.fee_account, 20), credit(bank.account, 20)])
    insert_match(conn, line, payment.id, method="FEE", fee=20, fee_entry=entry)
    set_state(conn, payment.id, "SETTLED")
    run_checks_now(conn)
    insert_lines(conn, entry, [debit(bank.fee_account, 50), credit(bank.account, 50)])


def test_fee_lines_added_after_an_early_check_are_checked_again(
    app_engine: Engine, bank: Bank
) -> None:
    with refused("settlement_match_agreement"), app_engine.begin() as conn:
        lines_after_an_early_check(conn, bank)


def test_without_the_line_trigger_a_fee_entry_grows_after_its_check(
    admin_conn: Connection, bank: Bank
) -> None:
    admin_conn.execute(text("DROP TRIGGER journal_line_settlement_fee ON journal_line"))
    lines_after_an_early_check(admin_conn, bank)
    run_checks_now(admin_conn)


# --- exceptions, outcomes and runs ----------------------------------------------------


def test_a_mismatched_payment_needs_its_exception(app_engine: Engine, bank: Bank) -> None:
    with refused("payment_settlement_agreement"), app_engine.begin() as conn:
        payment = awaiting(conn, bank)
        set_state(conn, payment.id, "MISMATCHED")


def mismatch_left_waiting(conn: Connection, bank: Bank) -> None:
    payment = awaiting(conn, bank)
    run_checks_now(conn)  # the posting's own checks
    conn.execute(text("SET CONSTRAINTS ALL DEFERRED"))
    batch, (line,) = insert_batch(conn, bank, [row_for(payment, amount=999)])
    insert_exception(conn, "AMOUNT_MISMATCH", batch, line_id=line, payment_id=payment.id)


def test_an_amount_mismatch_moves_its_payment_to_mismatched(app_engine: Engine, bank: Bank) -> None:
    with refused("payment_settlement_agreement"), app_engine.begin() as conn:
        mismatch_left_waiting(conn, bank)


def test_without_the_trigger_a_mismatch_leaves_its_payment_waiting(
    admin_conn: Connection, bank: Bank
) -> None:
    admin_conn.execute(
        text("DROP TRIGGER reconciliation_exception_outcome ON reconciliation_exception")
    )
    mismatch_left_waiting(admin_conn, bank)
    run_checks_now(admin_conn)


@pytest.mark.parametrize(
    ("kind", "line", "payment"),
    [
        ("MISSING_INTERNALLY", True, True),
        ("AMBIGUOUS_MATCH", False, False),
        ("DUPLICATE_SETTLEMENT", True, False),
        ("MISSING_IN_SETTLEMENT", True, True),
    ],
)
def test_an_exception_names_what_its_kind_requires(
    app_engine: Engine, bank: Bank, kind: str, line: bool, payment: bool
) -> None:
    with refused("ck_reconciliation_exception_kind_names"), app_engine.begin() as conn:
        waiting = awaiting(conn, bank)
        batch, (line_id,) = insert_batch(conn, bank, [Row("b-1", "IN", 7)])
        insert_exception(
            conn,
            kind,
            batch,
            line_id=line_id if line else None,
            payment_id=waiting.id if payment else None,
        )


def test_without_the_check_an_exception_names_nothing(admin_conn: Connection, bank: Bank) -> None:
    admin_conn.execute(
        text(
            "ALTER TABLE reconciliation_exception "
            "DROP CONSTRAINT ck_reconciliation_exception_kind_names"
        )
    )
    batch, _ = insert_batch(admin_conn, bank, [])
    insert_exception(admin_conn, "MISSING_INTERNALLY", batch)


def two_outcomes(conn: Connection, bank: Bank, second: str) -> None:
    payment = awaiting(conn, bank)
    batch, (line,) = insert_batch(conn, bank, [row_for(payment)])
    insert_match(conn, line, payment.id)
    set_state(conn, payment.id, "SETTLED")
    insert_exception(conn, second, batch, line_id=line, payment_id=None)


def test_a_matched_line_cannot_also_be_missing(app_engine: Engine, bank: Bank) -> None:
    with refused("settlement_line_outcome"), app_engine.begin() as conn:
        two_outcomes(conn, bank, "MISSING_INTERNALLY")


def test_a_late_settlement_needs_a_match(app_engine: Engine, bank: Bank) -> None:
    with refused("settlement_line_outcome"), app_engine.begin() as conn:
        payment = awaiting(conn, bank)
        batch, (line,) = insert_batch(conn, bank, [row_for(payment, amount=5)])
        insert_exception(conn, "MISSING_INTERNALLY", batch, line_id=line)
        insert_exception(conn, "LATE_SETTLEMENT", batch, line_id=line, payment_id=payment.id)


def test_without_the_outcome_triggers_a_line_ends_twice(admin_conn: Connection, bank: Bank) -> None:
    admin_conn.execute(text("DROP TRIGGER settlement_match_outcome ON settlement_match"))
    admin_conn.execute(
        text("DROP TRIGGER reconciliation_exception_outcome ON reconciliation_exception")
    )
    two_outcomes(admin_conn, bank, "MISSING_INTERNALLY")
    run_checks_now(admin_conn)


def test_a_run_cannot_finish_with_a_line_left_over(app_engine: Engine, bank: Bank) -> None:
    with refused("reconciliation_run_complete"), app_engine.begin() as conn:
        batch, _ = insert_batch(conn, bank, [Row("b-1", "IN", 7)])
        finish_run(conn, batch)


def test_without_the_check_a_run_finishes_with_a_line_left_over(
    admin_conn: Connection, bank: Bank
) -> None:
    admin_conn.execute(text("DROP TRIGGER reconciliation_run_complete ON reconciliation_run"))
    batch, _ = insert_batch(admin_conn, bank, [Row("b-1", "IN", 7)])
    finish_run(admin_conn, batch)
    run_checks_now(admin_conn)


def test_a_batch_is_reconciled_once(app_engine: Engine, bank: Bank) -> None:
    with app_engine.begin() as conn:
        batch, _ = insert_batch(conn, bank, [])
        finish_run(conn, batch)
    with refused("pk_reconciliation_run"), app_engine.begin() as conn:
        finish_run(conn, batch)


# --- append-only and audited -----------------------------------------------------------

# Each table with a column an UPDATE could name (identity columns refuse it themselves),
# in the order their rows can be deleted.
APPEND_ONLY = {
    "reconciliation_run": "completed_at",
    "reconciliation_exception": "evidence",
    "settlement_match": "fee_minor",
    "settlement_line": "bank_ref",
    "settlement_batch": "actor",
}


def one_of_everything(conn: Connection, bank: Bank) -> Payment:
    payment = awaiting(conn, bank)
    batch, (line, extra) = insert_batch(conn, bank, [row_for(payment), Row("b-2", "OUT", 9)])
    insert_match(conn, line, payment.id)
    set_state(conn, payment.id, "SETTLED")
    insert_exception(conn, "MISSING_INTERNALLY", batch, line_id=extra)
    finish_run(conn, batch)
    return payment


@pytest.mark.parametrize("table", sorted(APPEND_ONLY))
@pytest.mark.parametrize("statement", ["UPDATE {} SET {key} = {key}", "DELETE FROM {}"])
def test_even_the_admin_role_cannot_change_settlement_records(
    admin_conn: Connection, bank: Bank, table: str, statement: str
) -> None:
    one_of_everything(admin_conn, bank)
    with refused("ledger_immutable"):
        admin_conn.execute(text(statement.format(table, key=APPEND_ONLY[table])))


@pytest.mark.parametrize("table", sorted(APPEND_ONLY))
def test_without_its_trigger_a_settlement_record_can_be_deleted(
    admin_conn: Connection, bank: Bank, table: str
) -> None:
    one_of_everything(admin_conn, bank)
    run_checks_now(admin_conn)
    admin_conn.execute(text("SET CONSTRAINTS ALL DEFERRED"))
    # A row its neighbours refer to goes after theirs, so all the guards go. Cases refer
    # to exceptions (ADR-0009), so they go first.
    for each in APPEND_ONLY:
        admin_conn.execute(text(f"DROP TRIGGER {each}_immutable ON {each}"))
    admin_conn.execute(text("DROP TRIGGER review_case_immutable ON review_case"))
    admin_conn.execute(text("DELETE FROM review_case"))
    order = list(APPEND_ONLY)
    for each in order[: order.index(table) + 1]:
        # `each` is a literal from this file.
        admin_conn.execute(text(f"DELETE FROM {each}"))  # noqa: S608


# Cases reference exceptions (ADR-0009), so CASCADE reaches them too.
CASE_TABLES = ("review_case", "case_decision", "case_approval")


def test_the_truncate_guard_on_batches_works_by_itself(admin_conn: Connection, bank: Bank) -> None:
    """CASCADE reaches every table below a batch; their guards go first."""
    one_of_everything(admin_conn, bank)
    run_checks_now(admin_conn)  # TRUNCATE refuses while checks are pending
    for table in [*set(APPEND_ONLY) - {"settlement_batch"}, *CASE_TABLES]:
        admin_conn.execute(text(f"DROP TRIGGER {table}_no_truncate ON {table}"))
    truncate = text("TRUNCATE settlement_batch CASCADE")
    with refused("ledger_immutable"), admin_conn.begin_nested():
        admin_conn.execute(truncate)
    admin_conn.execute(text("DROP TRIGGER settlement_batch_no_truncate ON settlement_batch"))
    admin_conn.execute(truncate)


AUDITED = [*sorted(APPEND_ONLY), "settlement_terms"]


def audited(conn: Connection, table: str) -> int:
    rows: int = conn.execute(
        text("SELECT count(*) FROM audit_log WHERE table_name = :table"), {"table": table}
    ).scalar_one()
    return rows


@pytest.mark.parametrize("table", AUDITED)
def test_every_settlement_write_is_audited(admin_conn: Connection, table: str) -> None:
    before = audited(admin_conn, table)
    one_of_everything(admin_conn, open_bank(admin_conn))
    assert audited(admin_conn, table) > before


@pytest.mark.parametrize("table", AUDITED)
def test_without_its_trigger_a_settlement_write_goes_unaudited(
    admin_conn: Connection, table: str
) -> None:
    admin_conn.execute(text(f"DROP TRIGGER {table}_audit ON {table}"))
    before = audited(admin_conn, table)
    one_of_everything(admin_conn, open_bank(admin_conn))
    assert audited(admin_conn, table) == before


def test_the_app_role_cannot_write_settlement_terms(app_engine: Engine, bank: Bank) -> None:
    with pytest.raises(DBAPIError), app_engine.begin() as conn:
        conn.execute(
            text("UPDATE settlement_terms SET fee_tolerance_minor = 1 WHERE account_id = :id"),
            {"id": bank.account},
        )
