"""The database's rules for cases, decisions and approvals (ADR-0009), shown with SQL
that bypasses the service. Each protection is shown refusing, then removed inside the
rolled-back transaction to show that it is what refuses."""

from collections.abc import Iterator
from contextlib import contextmanager
from uuid import UUID

import pytest
from ledger_sql import (
    constraint_of,
    credit,
    debit,
    insert_lines,
    open_account,
    post,
    redefine_check,
    run_checks_now,
    set_state,
)
from settlement_sql import (
    Bank,
    Row,
    awaiting,
    finish_run,
    insert_batch,
    insert_exception,
    insert_match,
    open_bank,
    row_for,
)
from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import DBAPIError


@pytest.fixture
def bank(admin_conn: Connection) -> Bank:
    return open_bank(admin_conn, differences=True)


def differences(bank: Bank) -> UUID:
    assert bank.difference_account is not None
    return bank.difference_account


@contextmanager
def refused(conn: Connection, constraint: str) -> Iterator[None]:
    """The statements inside fail on `constraint`; the transaction carries on."""
    with pytest.raises(DBAPIError) as caught, conn.begin_nested():
        yield
    assert constraint_of(caught.value) == constraint


def latest_case(conn: Connection) -> int:
    case_id: int = conn.execute(text("SELECT max(id) FROM review_case")).scalar_one()
    return case_id


def missing_line(conn: Connection, bank: Bank, direction: str = "IN") -> tuple[int, int]:
    """(case, line): a line of 55 that names nothing, MISSING_INTERNALLY."""
    batch, (line,) = insert_batch(conn, bank, [Row("b-1", direction, 55)])
    insert_exception(conn, "MISSING_INTERNALLY", batch, line_id=line)
    finish_run(conn, batch)
    return latest_case(conn), line


def mismatch(conn: Connection, bank: Bank) -> tuple[int, int, UUID]:
    """(case, line, payment): a payment of 100 whose line says 150."""
    payment = awaiting(conn, bank)
    batch, (line,) = insert_batch(conn, bank, [row_for(payment, amount=150)])
    insert_exception(conn, "AMOUNT_MISMATCH", batch, line_id=line, payment_id=payment.id)
    set_state(conn, payment.id, "MISMATCHED")
    finish_run(conn, batch)
    return latest_case(conn), line, payment.id


def missing_payment(conn: Connection, bank: Bank) -> tuple[int, UUID]:
    """(case, payment): a waiting payment that a file left out, MISSING_IN_SETTLEMENT."""
    payment = awaiting(conn, bank)
    batch, _ = insert_batch(conn, bank, [])
    insert_exception(conn, "MISSING_IN_SETTLEMENT", batch, payment_id=payment.id)
    finish_run(conn, batch)
    return latest_case(conn), payment.id


def late(conn: Connection, bank: Bank) -> int:
    """A LATE_SETTLEMENT case: matched, but after the terms' window."""
    payment = awaiting(conn, bank)
    batch, (line,) = insert_batch(conn, bank, [row_for(payment)])
    insert_match(conn, line, payment.id)
    set_state(conn, payment.id, "SETTLED")
    insert_exception(conn, "LATE_SETTLEMENT", batch, line_id=line, payment_id=payment.id)
    finish_run(conn, batch)
    return latest_case(conn)


def decide(
    conn: Connection, case_id: int, outcome: str, payment: UUID | None = None, by: str = "maker"
) -> int:
    decision_id: int = conn.execute(
        text(
            "INSERT INTO case_decision (case_id, outcome, payment_id, reason, decided_by, "
            "idempotency_key, fingerprint) VALUES (:case, :outcome, :payment, 'checked', :by, "
            "gen_random_uuid()::text, repeat('a', 64)) RETURNING id"
        ),
        {"case": case_id, "outcome": outcome, "payment": payment, "by": by},
    ).scalar_one()
    return decision_id


def approve(
    conn: Connection,
    decision_id: int,
    *,
    verdict: str = "APPROVED",
    by: str = "checker",
    entry: UUID | None = None,
    case_id: int | None = None,
) -> int:
    approval_id: int = conn.execute(
        text(
            "INSERT INTO case_approval (decision_id, case_id, verdict, reason, approved_by, "
            "idempotency_key, fingerprint, entry_id) VALUES (:decision, "
            "coalesce(:case, (SELECT case_id FROM case_decision WHERE id = :decision)), "
            ":verdict, 'agreed', :by, gen_random_uuid()::text, repeat('b', 64), :entry) "
            "RETURNING id"
        ),
        {"decision": decision_id, "case": case_id, "verdict": verdict, "by": by, "entry": entry},
    ).scalar_one()
    return approval_id


def checks_pass_so_far(conn: Connection) -> None:
    """Run the pending deferred checks now, then defer the later ones again."""
    run_checks_now(conn)
    conn.execute(text("SET CONSTRAINTS ALL DEFERRED"))


def cases_of(conn: Connection, column: str, subject: int) -> int:
    count: int = conn.execute(
        text(f"SELECT count(*) FROM review_case WHERE {column} = :id"),  # noqa: S608 literal
        {"id": subject},
    ).scalar_one()
    return count


# --- every flag and exception has its case ---------------------------------------------


@pytest.mark.parametrize("trigger", [True, False])
def test_an_exception_opens_its_case_through_a_trigger(
    admin_conn: Connection, bank: Bank, trigger: bool
) -> None:
    if not trigger:
        admin_conn.execute(
            text("DROP TRIGGER reconciliation_exception_case ON reconciliation_exception")
        )
    batch, (line,) = insert_batch(admin_conn, bank, [Row("b-1", "IN", 55)])
    insert_exception(admin_conn, "MISSING_INTERNALLY", batch, line_id=line)
    exception = admin_conn.execute(
        text("SELECT id FROM reconciliation_exception WHERE settlement_line_id = :l"), {"l": line}
    ).scalar_one()
    assert cases_of(admin_conn, "exception_id", exception) == (1 if trigger else 0)


@pytest.mark.parametrize("trigger", [True, False])
def test_a_flag_opens_its_case_through_a_trigger(admin_conn: Connection, trigger: bool) -> None:
    if not trigger:
        admin_conn.execute(
            text("DROP TRIGGER reconciliation_anomalies_case ON reconciliation_anomalies")
        )
    a, b = (
        open_account(admin_conn, allow_negative=True),
        open_account(admin_conn, allow_negative=True),
    )
    flag = admin_conn.execute(
        text(
            "INSERT INTO reconciliation_anomalies (source, anomaly_score, entry_id, evidence) "
            "VALUES ('MODEL', 0.5, :entry, '{}') RETURNING id"
        ),
        {"entry": post(admin_conn, [debit(a, 1), credit(b, 1)])},
    ).scalar_one()
    assert cases_of(admin_conn, "anomaly_id", flag) == (1 if trigger else 0)


def test_a_case_has_exactly_one_subject(admin_conn: Connection) -> None:
    with refused(admin_conn, "ck_review_case_one_subject"):
        admin_conn.execute(text("INSERT INTO review_case DEFAULT VALUES"))
    admin_conn.execute(text("ALTER TABLE review_case DROP CONSTRAINT ck_review_case_one_subject"))
    admin_conn.execute(text("INSERT INTO review_case DEFAULT VALUES"))


# --- decisions -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "outcome", ["FALSE_POSITIVE", "CONFIRMED", "ACKNOWLEDGED", "REVERSE_PAYMENT"]
)
def test_the_database_allows_only_the_outcomes_of_the_cases_kind(
    admin_conn: Connection, bank: Bank, outcome: str
) -> None:
    case_id, _ = missing_line(admin_conn, bank)
    with refused(admin_conn, "case_outcome"):
        decide(admin_conn, case_id, outcome)
    admin_conn.execute(text("DROP TRIGGER case_decision_allowed ON case_decision"))
    decide(admin_conn, case_id, outcome)


def test_a_match_must_name_a_payment_the_line_can_settle(
    admin_conn: Connection, bank: Bank
) -> None:
    outgoing = awaiting(admin_conn, bank, "OUT")
    case_id, _ = missing_line(admin_conn, bank, "IN")
    with refused(admin_conn, "case_outcome"):
        decide(admin_conn, case_id, "MATCH_PAYMENT", outgoing.id)
    admin_conn.execute(text("DROP TRIGGER case_decision_allowed ON case_decision"))
    decide(admin_conn, case_id, "MATCH_PAYMENT", outgoing.id)


def test_only_a_match_names_a_payment(admin_conn: Connection, bank: Bank) -> None:
    """The trigger is dropped, so that the CHECK answers for itself."""
    case_id, _ = missing_line(admin_conn, bank)
    admin_conn.execute(text("DROP TRIGGER case_decision_allowed ON case_decision"))
    with refused(admin_conn, "ck_case_decision_payment_named"):
        decide(admin_conn, case_id, "MATCH_PAYMENT")
    admin_conn.execute(
        text("ALTER TABLE case_decision DROP CONSTRAINT ck_case_decision_payment_named")
    )
    decide(admin_conn, case_id, "MATCH_PAYMENT")


def test_a_label_is_final_by_the_trigger_and_by_the_index(
    admin_conn: Connection, bank: Bank
) -> None:
    case_id = late(admin_conn, bank)
    decide(admin_conn, case_id, "ACKNOWLEDGED")
    with refused(admin_conn, "case_decided"):
        decide(admin_conn, case_id, "ACKNOWLEDGED")
    admin_conn.execute(text("DROP TRIGGER case_decision_allowed ON case_decision"))
    with refused(admin_conn, "ix_case_decision_case_id"):
        decide(admin_conn, case_id, "ACKNOWLEDGED")
    admin_conn.execute(text("DROP INDEX ix_case_decision_case_id"))
    decide(admin_conn, case_id, "ACKNOWLEDGED")


def test_an_approved_proposal_is_final(admin_conn: Connection, bank: Bank) -> None:
    case_id, _ = missing_line(admin_conn, bank)
    approve(admin_conn, decide(admin_conn, case_id, "WRITE_OFF"))
    with refused(admin_conn, "case_decided"):
        decide(admin_conn, case_id, "WRITE_OFF")


def test_a_case_has_one_proposal_waiting_at_a_time(admin_conn: Connection, bank: Bank) -> None:
    case_id, _ = missing_line(admin_conn, bank)
    decide(admin_conn, case_id, "WRITE_OFF")
    with refused(admin_conn, "case_open_proposal"):
        decide(admin_conn, case_id, "WRITE_OFF", by="other")
    admin_conn.execute(text("DROP TRIGGER case_decision_allowed ON case_decision"))
    decide(admin_conn, case_id, "WRITE_OFF", by="other")


def test_a_case_is_approved_once_by_the_index(admin_conn: Connection, bank: Bank) -> None:
    """With the decision trigger gone, a case can have two proposals; the index still
    lets only one of them be approved."""
    case_id, _ = missing_line(admin_conn, bank)
    admin_conn.execute(text("DROP TRIGGER case_decision_allowed ON case_decision"))
    first, second = (
        decide(admin_conn, case_id, "WRITE_OFF"),
        decide(admin_conn, case_id, "WRITE_OFF"),
    )
    approve(admin_conn, first)
    with refused(admin_conn, "ix_case_approval_case_id"):
        approve(admin_conn, second)
    admin_conn.execute(text("DROP INDEX ix_case_approval_case_id"))
    approve(admin_conn, second)


def test_a_decision_needs_read_committed(app_engine: Engine, admin_engine: Engine) -> None:
    with admin_engine.begin() as conn:
        case_id, _ = missing_line(conn, open_bank(conn, differences=True))
    with (
        pytest.raises(DBAPIError) as caught,
        app_engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn,
    ):
        decide(conn, case_id, "WRITE_OFF")
    assert constraint_of(caught.value) == "case_isolation_level"


# --- approvals -------------------------------------------------------------------------


@pytest.mark.parametrize("verdict", ["APPROVED", "REJECTED"])
def test_the_proposer_cannot_answer_their_own_proposal(
    admin_conn: Connection, bank: Bank, verdict: str
) -> None:
    case_id, _ = missing_line(admin_conn, bank)
    proposal = decide(admin_conn, case_id, "WRITE_OFF", by="maker")
    with refused(admin_conn, "case_second_person"):
        approve(admin_conn, proposal, verdict=verdict, by="maker")
    admin_conn.execute(text("DROP TRIGGER case_approval_allowed ON case_approval"))
    approve(admin_conn, proposal, verdict=verdict, by="maker")


def test_a_label_takes_no_approval(admin_conn: Connection, bank: Bank) -> None:
    label = decide(admin_conn, late(admin_conn, bank), "ACKNOWLEDGED")
    with refused(admin_conn, "case_approval_target"):
        approve(admin_conn, label, verdict="REJECTED")
    admin_conn.execute(text("DROP TRIGGER case_approval_allowed ON case_approval"))
    approve(admin_conn, label, verdict="REJECTED")


def test_a_proposal_is_answered_once(admin_conn: Connection, bank: Bank) -> None:
    case_id, _ = missing_line(admin_conn, bank)
    proposal = decide(admin_conn, case_id, "WRITE_OFF")
    approve(admin_conn, proposal, verdict="REJECTED")
    with refused(admin_conn, "uq_case_approval_decision_id"):
        approve(admin_conn, proposal, verdict="REJECTED", by="third")
    checks_pass_so_far(admin_conn)  # ALTER TABLE refuses while checks are pending
    admin_conn.execute(
        text("ALTER TABLE case_approval DROP CONSTRAINT uq_case_approval_decision_id")
    )
    approve(admin_conn, proposal, verdict="REJECTED", by="third")


def test_a_rejection_posts_nothing(admin_conn: Connection, bank: Bank) -> None:
    case_id, _ = missing_line(admin_conn, bank)
    proposal = decide(admin_conn, case_id, "WRITE_OFF")
    entry = post(admin_conn, [debit(bank.account, 55), credit(differences(bank), 55)])
    with refused(admin_conn, "ck_case_approval_entry_if_approved"):
        approve(admin_conn, proposal, verdict="REJECTED", entry=entry)
    admin_conn.execute(
        text("ALTER TABLE case_approval DROP CONSTRAINT ck_case_approval_entry_if_approved")
    )
    approve(admin_conn, proposal, verdict="REJECTED", entry=entry)


def test_an_approval_belongs_to_its_proposals_case(admin_conn: Connection, bank: Bank) -> None:
    case_id, _ = missing_line(admin_conn, bank)
    other_case, _ = missing_line(admin_conn, bank)
    proposal = decide(admin_conn, case_id, "WRITE_OFF")
    with refused(admin_conn, "fk_case_approval_decision_id_case_decision"):
        approve(admin_conn, proposal, case_id=other_case)
    admin_conn.execute(
        text("ALTER TABLE case_approval DROP CONSTRAINT fk_case_approval_decision_id_case_decision")
    )
    approve(admin_conn, proposal, case_id=other_case)


# --- an approval has exactly its effect, at commit -------------------------------------


def write_off_without_its_entry(conn: Connection, bank: Bank) -> None:
    case_id, _ = missing_line(conn, bank)
    checks_pass_so_far(conn)  # only the approval's own check is left pending
    approve(conn, decide(conn, case_id, "WRITE_OFF"))


def write_off_of_the_wrong_amount(conn: Connection, bank: Bank) -> None:
    case_id, _ = missing_line(conn, bank)
    entry = post(conn, [debit(bank.account, 54), credit(differences(bank), 54)])
    checks_pass_so_far(conn)  # only the approval's own check is left pending
    approve(conn, decide(conn, case_id, "WRITE_OFF"), entry=entry)


def write_off_the_wrong_way(conn: Connection, bank: Bank) -> None:
    case_id, _ = missing_line(conn, bank, "IN")
    entry = post(conn, [debit(differences(bank), 55), credit(bank.account, 55)])
    checks_pass_so_far(conn)  # only the approval's own check is left pending
    approve(conn, decide(conn, case_id, "WRITE_OFF"), entry=entry)


def match_that_settles_nothing(conn: Connection, bank: Bank) -> None:
    case_id, _, payment = mismatch(conn, bank)
    entry = post(conn, [debit(bank.account, 50), credit(differences(bank), 50)])
    checks_pass_so_far(conn)  # only the approval's own check is left pending
    approve(conn, decide(conn, case_id, "MATCH_PAYMENT", payment), entry=entry)


def reversal_that_reverses_nothing(conn: Connection, bank: Bank) -> None:
    case_id, _ = missing_payment(conn, bank)
    checks_pass_so_far(conn)  # only the approval's own check is left pending
    approve(conn, decide(conn, case_id, "REVERSE_PAYMENT"))


WITHOUT_EFFECT = [
    write_off_without_its_entry,
    write_off_of_the_wrong_amount,
    write_off_the_wrong_way,
    match_that_settles_nothing,
    reversal_that_reverses_nothing,
]


@pytest.mark.parametrize("approval", WITHOUT_EFFECT)
def test_an_approval_without_its_effect_fails_at_commit(
    admin_conn: Connection, bank: Bank, approval: object
) -> None:
    approval(admin_conn, bank)  # type: ignore[operator]
    with refused(admin_conn, "case_approval_effect"):
        run_checks_now(admin_conn)


@pytest.mark.parametrize("approval", WITHOUT_EFFECT)
def test_without_its_trigger_an_approval_need_not_have_its_effect(
    admin_conn: Connection, bank: Bank, approval: object
) -> None:
    admin_conn.execute(text("DROP TRIGGER case_approval_effect ON case_approval"))
    approval(admin_conn, bank)  # type: ignore[operator]
    run_checks_now(admin_conn)


def test_lines_added_to_an_approvals_entry_are_checked_again(
    admin_conn: Connection, bank: Bank
) -> None:
    case_id, _ = missing_line(admin_conn, bank)
    entry = post(admin_conn, [debit(bank.account, 55), credit(differences(bank), 55)])
    approve(admin_conn, decide(admin_conn, case_id, "WRITE_OFF"), entry=entry)
    checks_pass_so_far(admin_conn)
    more = [debit(bank.account, 1), credit(differences(bank), 1)]
    with refused(admin_conn, "case_approval_effect"):
        insert_lines(admin_conn, entry, more)
        run_checks_now(admin_conn)
    admin_conn.execute(text("SET CONSTRAINTS ALL DEFERRED"))
    admin_conn.execute(text("DROP TRIGGER journal_line_case_effect ON journal_line"))
    insert_lines(admin_conn, entry, more)
    run_checks_now(admin_conn)


# --- the settlement rules, widened only for an approved decision ---------------------------

WITHOUT_MANUAL_RULE = ("OR (v.method = 'MANUAL' AND NOT EXISTS (", "OR (false AND NOT EXISTS (")


def test_a_manual_match_needs_its_approved_decision(admin_conn: Connection, bank: Bank) -> None:
    payment = awaiting(admin_conn, bank)
    _, line = missing_line(admin_conn, bank)
    checks_pass_so_far(admin_conn)
    with refused(admin_conn, "settlement_match_agreement"):
        insert_match(admin_conn, line, payment.id, method="MANUAL")
        set_state(admin_conn, payment.id, "SETTLED")
        run_checks_now(admin_conn)
    admin_conn.execute(text("SET CONSTRAINTS ALL DEFERRED"))
    redefine_check(admin_conn, *WITHOUT_MANUAL_RULE, "settlement_check_match(bigint)")
    insert_match(admin_conn, line, payment.id, method="MANUAL")
    set_state(admin_conn, payment.id, "SETTLED")
    run_checks_now(admin_conn)


def test_a_manual_match_only_ends_a_line_beside_its_one_exception(
    admin_conn: Connection, bank: Bank
) -> None:
    """The match rule is weakened first, so that the outcome rule answers for itself."""
    payment = awaiting(admin_conn, bank)
    _, (line,) = insert_batch(admin_conn, bank, [Row("b-1", "IN", 55)])
    checks_pass_so_far(admin_conn)
    redefine_check(admin_conn, *WITHOUT_MANUAL_RULE, "settlement_check_match(bigint)")
    with refused(admin_conn, "settlement_line_outcome"):
        insert_match(admin_conn, line, payment.id, method="MANUAL")
        set_state(admin_conn, payment.id, "SETTLED")
        run_checks_now(admin_conn)
    admin_conn.execute(text("SET CONSTRAINTS ALL DEFERRED"))
    redefine_check(
        admin_conn,
        "OR (v_manual > 0 AND (v_matches > 1 OR v_endings <> 1))",
        "",
        "settlement_check_outcome()",
    )
    insert_match(admin_conn, line, payment.id, method="MANUAL")
    set_state(admin_conn, payment.id, "SETTLED")
    run_checks_now(admin_conn)


def test_a_mismatched_payment_settles_only_once_its_mismatch_is_resolved(
    admin_conn: Connection, bank: Bank
) -> None:
    _, line, payment = mismatch(admin_conn, bank)
    checks_pass_so_far(admin_conn)
    redefine_check(admin_conn, *WITHOUT_MANUAL_RULE, "settlement_check_match(bigint)")
    with refused(admin_conn, "payment_settlement_agreement"):
        insert_match(admin_conn, line, payment, method="MANUAL")
        set_state(admin_conn, payment, "SETTLED")
        run_checks_now(admin_conn)
    admin_conn.execute(text("SET CONSTRAINTS ALL DEFERRED"))
    redefine_check(
        admin_conn, "(NOT v_mismatched OR v_resolved)", "true", "payment_check_agreement(uuid)"
    )
    insert_match(admin_conn, line, payment, method="MANUAL")
    set_state(admin_conn, payment, "SETTLED")
    run_checks_now(admin_conn)


def reverse_and_return(conn: Connection, payment: UUID) -> None:
    original = conn.execute(
        text(
            "SELECT id FROM journal_entry WHERE transaction_id = :p AND reverses_entry_id IS NULL"
        ),
        {"p": payment},
    ).scalar_one()
    mirror = conn.execute(
        text("SELECT account_id, direction, amount_minor FROM journal_line WHERE entry_id = :e"),
        {"e": original},
    ).all()
    post(
        conn,
        [
            (credit if row.direction == "DEBIT" else debit)(row.account_id, row.amount_minor)
            for row in mirror
        ],
        reverses=original,
        payment=payment,
    )
    set_state(conn, payment, "RETURNED")


def test_a_returned_payment_needs_an_approved_reversal(
    admin_engine: Engine, admin_conn: Connection
) -> None:
    with admin_engine.begin() as conn:  # a reversal needs its original committed
        _, payment = missing_payment(conn, open_bank(conn, differences=True))
    with refused(admin_conn, "payment_settlement_agreement"):
        reverse_and_return(admin_conn, payment)
        run_checks_now(admin_conn)
    admin_conn.execute(text("SET CONSTRAINTS ALL DEFERRED"))
    redefine_check(
        admin_conn,
        "WHEN 'RETURNED' THEN v_external AND v_returned",
        "WHEN 'RETURNED' THEN v_external",
        "payment_check_agreement(uuid)",
    )
    reverse_and_return(admin_conn, payment)
    run_checks_now(admin_conn)


@pytest.mark.parametrize("wrong", ["external account", "liability", "may not go negative"])
def test_the_differences_account_is_an_internal_expense_account_that_may_go_negative(
    admin_conn: Connection, bank: Bank, wrong: str
) -> None:
    account = {
        "external account": lambda: open_account(
            admin_conn, account_type="ASSET", allow_negative=True, settles_externally=True
        ),
        "liability": lambda: open_account(
            admin_conn, account_type="LIABILITY", allow_negative=True
        ),
        "may not go negative": lambda: open_account(admin_conn, account_type="EXPENSE"),
    }[wrong]()
    change = text("UPDATE settlement_terms SET difference_account_id = :d WHERE account_id = :a")
    with refused(admin_conn, "settlement_terms_accounts"):
        admin_conn.execute(change, {"d": account, "a": bank.account})
    redefine_check(
        admin_conn,
        "(NEW.difference_account_id IS NOT NULL AND NOT EXISTS (",
        "(false AND NOT EXISTS (",
        "settlement_check_terms()",
    )
    admin_conn.execute(change, {"d": account, "a": bank.account})


def test_the_differences_account_is_not_the_bank_account(
    admin_conn: Connection, bank: Bank
) -> None:
    admin_conn.execute(text("DROP TRIGGER settlement_terms_accounts ON settlement_terms"))
    change = text("UPDATE settlement_terms SET difference_account_id = account_id")
    with refused(admin_conn, "ck_settlement_terms_difference_account_differs"):
        admin_conn.execute(change)
    admin_conn.execute(
        text(
            "ALTER TABLE settlement_terms "
            "DROP CONSTRAINT ck_settlement_terms_difference_account_differs"
        )
    )
    admin_conn.execute(change)


# --- append-only and audited -----------------------------------------------------------

# table -> a column to "change"; in the order a row's dependants come first
CASE_TABLES = {"case_approval": "reason", "case_decision": "reason", "review_case": "opened_at"}


def one_of_each(conn: Connection, bank: Bank) -> None:
    case_id, _ = missing_line(conn, bank)
    approve(conn, decide(conn, case_id, "WRITE_OFF"), verdict="REJECTED")
    checks_pass_so_far(conn)  # TRUNCATE refuses while checks are pending


@pytest.mark.parametrize("table", CASE_TABLES)
@pytest.mark.parametrize("statement", ["UPDATE {} SET {key} = {key}", "DELETE FROM {}"])
def test_even_the_admin_role_cannot_change_case_records(
    admin_conn: Connection, bank: Bank, table: str, statement: str
) -> None:
    one_of_each(admin_conn, bank)
    with refused(admin_conn, "ledger_immutable"):
        admin_conn.execute(text(statement.format(table, key=CASE_TABLES[table])))


@pytest.mark.parametrize("table", CASE_TABLES)
def test_without_its_trigger_a_case_record_can_be_deleted(
    admin_conn: Connection, bank: Bank, table: str
) -> None:
    one_of_each(admin_conn, bank)
    order = list(CASE_TABLES)
    for each in order[: order.index(table) + 1]:  # its dependants first
        admin_conn.execute(text(f"DROP TRIGGER {each}_immutable ON {each}"))
        admin_conn.execute(text(f"DELETE FROM {each}"))  # noqa: S608 literal


@pytest.mark.parametrize("table", CASE_TABLES)
def test_the_truncate_guard_on_each_case_table_works_by_itself(
    admin_conn: Connection, bank: Bank, table: str
) -> None:
    one_of_each(admin_conn, bank)
    order = list(CASE_TABLES)
    for each in order[: order.index(table)]:  # CASCADE reaches its dependants
        admin_conn.execute(text(f"DROP TRIGGER {each}_no_truncate ON {each}"))
    truncate = text(f"TRUNCATE {table} CASCADE")
    with refused(admin_conn, "ledger_immutable"):
        admin_conn.execute(truncate)
    admin_conn.execute(text(f"DROP TRIGGER {table}_no_truncate ON {table}"))
    admin_conn.execute(truncate)


def audited(conn: Connection, table: str) -> int:
    count: int = conn.execute(
        text("SELECT count(*) FROM audit_log WHERE table_name = :t AND action = 'INSERT'"),
        {"t": table},
    ).scalar_one()
    return count


@pytest.mark.parametrize("table", CASE_TABLES)
def test_every_case_record_is_audited_and_the_trigger_is_what_does_it(
    admin_conn: Connection, bank: Bank, table: str
) -> None:
    before = audited(admin_conn, table)
    one_of_each(admin_conn, bank)
    assert audited(admin_conn, table) == before + 1
    admin_conn.execute(text(f"DROP TRIGGER {table}_audit ON {table}"))
    one_of_each(admin_conn, bank)
    assert audited(admin_conn, table) == before + 1
