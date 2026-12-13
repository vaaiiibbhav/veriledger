"""Cases, decisions and approvals through the service (ADR-0009). The cases come from
real reconciliation runs, so each one is what a person would actually be shown."""

from datetime import date, timedelta
from uuid import UUID, uuid4

import pytest
from ledger_sql import Payment, balance, credit, debit, open_account, post
from settlement_sql import Bank, Row, awaiting, india_today, open_bank, row_for, settlement_file
from sqlalchemy import Engine, text

from veriledger.cases import service
from veriledger.cases.models import Outcome, Verdict
from veriledger.ledger import errors
from veriledger.ledger.service import domain_errors
from veriledger.reconciliation.service import import_batch, reconcile

MAKER, CHECKER = "ops:maker", "ops:checker"


@pytest.fixture
def bank(admin_engine: Engine) -> Bank:
    with admin_engine.begin() as conn:
        return open_bank(conn, differences=True)


@pytest.fixture
def today(app_engine: Engine) -> date:
    with app_engine.connect() as conn:
        return india_today(conn)


def waiting(engine: Engine, bank: Bank, direction: str = "IN", amount: int = 10_000) -> Payment:
    with engine.begin() as conn:
        return awaiting(conn, bank, direction, amount)


def settle(engine: Engine, bank: Bank, rows: list[Row], value_date: date) -> UUID:
    batch_id = import_batch(
        engine,
        account_id=bank.account,
        batch_ref=f"batch-{uuid4()}",
        value_date=value_date,
        data=settlement_file(rows),
        actor="ops:tests",
    ).batch_id
    with domain_errors(), engine.begin() as conn:
        reconcile(conn, batch_id)
    return batch_id


def case_of(engine: Engine, batch: UUID, kind: str) -> int:
    with engine.connect() as conn:
        case_id: int = conn.execute(
            text(
                "SELECT c.id FROM review_case c JOIN reconciliation_exception x "
                "ON x.id = c.exception_id WHERE x.batch_id = :batch AND x.kind = :kind"
            ),
            {"batch": batch, "kind": kind},
        ).scalar_one()
    return case_id


def status(engine: Engine, case_id: int) -> str:
    with engine.connect() as conn:
        found: str = conn.execute(
            text("SELECT status FROM review_case_status WHERE case_id = :id"), {"id": case_id}
        ).scalar_one()
    return found


def state_of(engine: Engine, payment_id: UUID) -> str:
    with engine.connect() as conn:
        state: str = conn.execute(
            text("SELECT state FROM payment_transaction WHERE id = :id"), {"id": payment_id}
        ).scalar_one()
    return state


def balance_of(engine: Engine, account: UUID | None) -> int:
    assert account is not None
    with engine.connect() as conn:
        return balance(conn, account)


def decide(
    engine: Engine,
    case_id: int,
    outcome: Outcome,
    payment: UUID | None = None,
    *,
    by: str = MAKER,
    key: str | None = None,
    reason: str = "checked against the bank statement",
) -> service.Decision:
    return service.decide(
        engine,
        case_id=case_id,
        outcome=outcome,
        payment_id=payment,
        reason=reason,
        client_id=by,
        idempotency_key=key or str(uuid4()),
        actor=f"tests:{by}",
    )


def answer(
    engine: Engine,
    decision_id: int,
    verdict: Verdict = Verdict.APPROVED,
    *,
    by: str = CHECKER,
    key: str | None = None,
    reason: str = "agreed",
) -> service.Approval:
    return service.answer(
        engine,
        decision_id=decision_id,
        verdict=verdict,
        reason=reason,
        client_id=by,
        idempotency_key=key or str(uuid4()),
        actor=f"tests:{by}",
    )


def match_of(engine: Engine, payment_id: UUID) -> tuple[int, str] | None:
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT settlement_line_id, method FROM settlement_match WHERE payment_id = :id"),
            {"id": payment_id},
        ).first()
    return None if row is None else (row.settlement_line_id, row.method)


def mismatched(
    engine: Engine, bank: Bank, today: date, direction: str, line: int
) -> tuple[Payment, UUID]:
    """A payment of 10,000 whose line says `line`: an AMOUNT_MISMATCH."""
    payment = waiting(engine, bank, direction)
    batch = settle(engine, bank, [row_for(payment, direction, amount=line)], today)
    return payment, batch


# --- cases -----------------------------------------------------------------------------


def test_every_exception_opens_a_case(app_engine: Engine, bank: Bank, today: date) -> None:
    batch = settle(app_engine, bank, [Row("b-1", "OUT", 55)], today)
    case_id = case_of(app_engine, batch, "MISSING_INTERNALLY")
    assert status(app_engine, case_id) == "OPEN"


def test_every_flag_opens_a_case(app_engine: Engine) -> None:
    with app_engine.begin() as conn:
        a, b = open_account(conn, allow_negative=True), open_account(conn, allow_negative=True)
        entry = post(conn, [debit(a, 1), credit(b, 1)])
        flag = conn.execute(
            text(
                "INSERT INTO reconciliation_anomalies (source, anomaly_score, entry_id, evidence) "
                "VALUES ('MODEL', 0.5, :entry, '{}') RETURNING id"
            ),
            {"entry": entry},
        ).scalar_one()
    with app_engine.connect() as conn:
        row = conn.execute(
            text("SELECT kind, status FROM review_case_status WHERE anomaly_id = :id"),
            {"id": flag},
        ).one()
    assert (row.kind, row.status) == ("RISK_FLAG", "OPEN")


def test_a_missing_payment_case_closes_when_a_later_file_settles_it(
    app_engine: Engine, bank: Bank, today: date
) -> None:
    payment = waiting(app_engine, bank)
    first = settle(app_engine, bank, [], today + timedelta(days=4))
    case_id = case_of(app_engine, first, "MISSING_IN_SETTLEMENT")
    settle(app_engine, bank, [row_for(payment)], today + timedelta(days=5))
    assert status(app_engine, case_id) == "SETTLED"
    with pytest.raises(errors.OutcomeNotAllowedError):
        decide(app_engine, case_id, Outcome.REVERSE_PAYMENT)


# --- decisions -------------------------------------------------------------------------


def test_a_label_is_final_at_once(app_engine: Engine, bank: Bank, today: date) -> None:
    payment = waiting(app_engine, bank)
    batch = settle(app_engine, bank, [row_for(payment)], today + timedelta(days=5))
    case_id = case_of(app_engine, batch, "LATE_SETTLEMENT")
    decide(app_engine, case_id, Outcome.ACKNOWLEDGED)
    assert status(app_engine, case_id) == "DECIDED"
    with pytest.raises(errors.CaseDecidedError):
        decide(app_engine, case_id, Outcome.ACKNOWLEDGED, by=CHECKER)


@pytest.mark.parametrize(
    "outcome", [Outcome.ACKNOWLEDGED, Outcome.REVERSE_PAYMENT, Outcome.FALSE_POSITIVE]
)
def test_an_outcome_the_kind_does_not_allow_is_refused(
    app_engine: Engine, bank: Bank, today: date, outcome: Outcome
) -> None:
    batch = settle(app_engine, bank, [Row("b-1", "IN", 55)], today)
    with pytest.raises(errors.OutcomeNotAllowedError):
        decide(app_engine, case_of(app_engine, batch, "MISSING_INTERNALLY"), outcome)


def test_a_match_must_name_a_payment_the_line_can_settle(
    app_engine: Engine, bank: Bank, today: date
) -> None:
    outgoing = waiting(app_engine, bank, "OUT")
    batch = settle(app_engine, bank, [Row("b-1", "IN", 55)], today)
    case_id = case_of(app_engine, batch, "MISSING_INTERNALLY")
    with pytest.raises(errors.OutcomeNotAllowedError):  # money out cannot settle money in
        decide(app_engine, case_id, Outcome.MATCH_PAYMENT, outgoing.id)
    with pytest.raises(errors.OutcomeNotAllowedError):
        decide(app_engine, case_id, Outcome.MATCH_PAYMENT, uuid4())


def test_an_unknown_case_is_not_found(app_engine: Engine) -> None:
    with pytest.raises(errors.CaseNotFoundError):
        decide(app_engine, 2**62, Outcome.ACKNOWLEDGED)


def test_a_decision_replays_and_a_changed_one_conflicts(
    app_engine: Engine, bank: Bank, today: date
) -> None:
    batch = settle(app_engine, bank, [Row("b-1", "IN", 55)], today)
    case_id = case_of(app_engine, batch, "MISSING_INTERNALLY")
    first = decide(app_engine, case_id, Outcome.WRITE_OFF, key="k-1")
    again = decide(app_engine, case_id, Outcome.WRITE_OFF, key="k-1")
    assert (again.id, again.replayed, first.replayed) == (first.id, True, False)
    with pytest.raises(errors.IdempotencyConflictError):
        decide(app_engine, case_id, Outcome.WRITE_OFF, key="k-1", reason="something else")


def test_a_case_has_one_proposal_waiting_at_a_time(
    app_engine: Engine, bank: Bank, today: date
) -> None:
    batch = settle(app_engine, bank, [Row("b-1", "IN", 55)], today)
    case_id = case_of(app_engine, batch, "MISSING_INTERNALLY")
    decide(app_engine, case_id, Outcome.WRITE_OFF)
    with pytest.raises(errors.ProposalPendingError):
        decide(app_engine, case_id, Outcome.WRITE_OFF, by=CHECKER)
    assert status(app_engine, case_id) == "OPEN"  # a proposal alone decides nothing


def test_a_rejected_proposal_moves_nothing_and_another_may_follow(
    app_engine: Engine, bank: Bank, today: date
) -> None:
    batch = settle(app_engine, bank, [Row("b-1", "IN", 55)], today)
    case_id = case_of(app_engine, batch, "MISSING_INTERNALLY")
    rejected = answer(
        app_engine, decide(app_engine, case_id, Outcome.WRITE_OFF).id, Verdict.REJECTED
    )
    assert rejected.entry_id is None
    assert balance_of(app_engine, bank.difference_account) == 0
    assert status(app_engine, case_id) == "OPEN"
    answer(app_engine, decide(app_engine, case_id, Outcome.WRITE_OFF).id)
    assert status(app_engine, case_id) == "DECIDED"


# --- approvals -------------------------------------------------------------------------


def test_the_proposer_cannot_approve_their_own_proposal(
    app_engine: Engine, bank: Bank, today: date
) -> None:
    batch = settle(app_engine, bank, [Row("b-1", "IN", 55)], today)
    proposal = decide(
        app_engine, case_of(app_engine, batch, "MISSING_INTERNALLY"), Outcome.WRITE_OFF
    )
    for verdict in Verdict:
        with pytest.raises(errors.SecondPersonRequiredError):
            answer(app_engine, proposal.id, verdict, by=MAKER)


def test_a_label_takes_no_approval(app_engine: Engine, bank: Bank, today: date) -> None:
    payment = waiting(app_engine, bank)
    batch = settle(app_engine, bank, [row_for(payment)], today + timedelta(days=5))
    label = decide(app_engine, case_of(app_engine, batch, "LATE_SETTLEMENT"), Outcome.ACKNOWLEDGED)
    with pytest.raises(errors.NotAProposalError):
        answer(app_engine, label.id)


def test_a_proposal_is_answered_once(app_engine: Engine, bank: Bank, today: date) -> None:
    batch = settle(app_engine, bank, [Row("b-1", "IN", 55)], today)
    proposal = decide(
        app_engine, case_of(app_engine, batch, "MISSING_INTERNALLY"), Outcome.WRITE_OFF
    )
    approval = answer(app_engine, proposal.id, key="a-1")
    assert answer(app_engine, proposal.id, key="a-1") == service.Approval(
        approval.id, proposal.id, Verdict.APPROVED, approval.entry_id, replayed=True
    )
    for verdict in Verdict:
        with pytest.raises(errors.ProposalAnsweredError):
            answer(app_engine, proposal.id, verdict, by="ops:third")


def test_an_unknown_decision_is_not_found(app_engine: Engine) -> None:
    with pytest.raises(errors.DecisionNotFoundError):
        answer(app_engine, 2**62)


@pytest.mark.parametrize(
    ("direction", "line", "bank_change"), [("IN", 10_150, 150), ("OUT", 10_700, -700)]
)
def test_matching_a_mismatched_payment_settles_it_and_posts_the_difference(
    app_engine: Engine, bank: Bank, today: date, direction: str, line: int, bank_change: int
) -> None:
    """IN: the bank received 150 more than the payment. OUT: it paid out 700 more, beyond
    the fee tolerance."""
    payment, batch = mismatched(app_engine, bank, today, direction, line)
    case_id = case_of(app_engine, batch, "AMOUNT_MISMATCH")
    before = balance_of(app_engine, bank.account)
    approval = answer(app_engine, decide(app_engine, case_id, Outcome.MATCH_PAYMENT, payment.id).id)

    assert approval.entry_id is not None
    assert state_of(app_engine, payment.id) == "SETTLED"
    assert match_of(app_engine, payment.id) is not None
    assert match_of(app_engine, payment.id)[1] == "MANUAL"  # type: ignore[index]
    assert balance_of(app_engine, bank.account) - before == bank_change
    assert status(app_engine, case_id) == "DECIDED"


def test_a_mismatch_can_only_be_matched_to_its_own_payment(
    app_engine: Engine, bank: Bank, today: date
) -> None:
    other = waiting(app_engine, bank)
    _, batch = mismatched(app_engine, bank, today, "IN", 10_150)
    with pytest.raises(errors.OutcomeNotAllowedError):
        decide(app_engine, case_of(app_engine, batch, "AMOUNT_MISMATCH"), Outcome.WRITE_OFF)
    with pytest.raises(errors.OutcomeNotAllowedError):
        decide(
            app_engine,
            case_of(app_engine, batch, "AMOUNT_MISMATCH"),
            Outcome.MATCH_PAYMENT,
            other.id,
        )


def test_an_ambiguous_line_can_settle_one_of_its_candidates_with_no_difference(
    app_engine: Engine, bank: Bank, today: date
) -> None:
    first, second = waiting(app_engine, bank), waiting(app_engine, bank)
    batch = settle(app_engine, bank, [Row("b-1", "IN", 10_000)], today)
    case_id = case_of(app_engine, batch, "AMBIGUOUS_MATCH")
    approval = answer(app_engine, decide(app_engine, case_id, Outcome.MATCH_PAYMENT, second.id).id)
    assert approval.entry_id is None  # the amounts agree: nothing to post
    assert (state_of(app_engine, first.id), state_of(app_engine, second.id)) == (
        "AWAITING_SETTLEMENT",
        "SETTLED",
    )


def test_an_ambiguous_line_cannot_settle_a_payment_outside_its_candidates(
    app_engine: Engine, bank: Bank, today: date
) -> None:
    waiting(app_engine, bank), waiting(app_engine, bank)
    batch = settle(app_engine, bank, [Row("b-1", "IN", 10_000)], today)
    later = waiting(app_engine, bank)
    with pytest.raises(errors.OutcomeNotAllowedError):
        decide(
            app_engine,
            case_of(app_engine, batch, "AMBIGUOUS_MATCH"),
            Outcome.MATCH_PAYMENT,
            later.id,
        )


def test_a_line_missing_internally_can_settle_a_waiting_payment(
    app_engine: Engine, bank: Bank, today: date
) -> None:
    payment = waiting(app_engine, bank, amount=10_000)
    batch = settle(app_engine, bank, [Row("b-1", "IN", 9_990)], today)  # unreferenced, no match
    case_id = case_of(app_engine, batch, "MISSING_INTERNALLY")
    before = balance_of(app_engine, bank.account)
    answer(app_engine, decide(app_engine, case_id, Outcome.MATCH_PAYMENT, payment.id).id)
    assert state_of(app_engine, payment.id) == "SETTLED"
    assert balance_of(app_engine, bank.account) - before == -10


@pytest.mark.parametrize(("direction", "bank_change"), [("IN", 55), ("OUT", -55)])
def test_writing_off_a_line_missing_internally_posts_it_against_differences(
    app_engine: Engine, bank: Bank, today: date, direction: str, bank_change: int
) -> None:
    batch = settle(app_engine, bank, [Row("b-1", direction, 55)], today)
    before = balance_of(app_engine, bank.account)
    answer(
        app_engine,
        decide(app_engine, case_of(app_engine, batch, "MISSING_INTERNALLY"), Outcome.WRITE_OFF).id,
    )
    assert balance_of(app_engine, bank.account) - before == bank_change
    assert balance_of(app_engine, bank.difference_account) == -bank_change


def test_a_duplicate_line_is_written_off(app_engine: Engine, bank: Bank, today: date) -> None:
    payment = waiting(app_engine, bank)
    batch = settle(app_engine, bank, [row_for(payment), row_for(payment)], today)
    before = balance_of(app_engine, bank.account)
    answer(
        app_engine,
        decide(
            app_engine, case_of(app_engine, batch, "DUPLICATE_SETTLEMENT"), Outcome.WRITE_OFF
        ).id,
    )
    assert balance_of(app_engine, bank.account) - before == 10_000
    assert state_of(app_engine, payment.id) == "SETTLED"


def test_a_payment_the_bank_never_moved_is_reversed_and_returned(
    app_engine: Engine, bank: Bank, today: date
) -> None:
    before = balance_of(app_engine, bank.account)
    payment = waiting(app_engine, bank)
    batch = settle(app_engine, bank, [], today + timedelta(days=4))
    case_id = case_of(app_engine, batch, "MISSING_IN_SETTLEMENT")
    approval = answer(app_engine, decide(app_engine, case_id, Outcome.REVERSE_PAYMENT).id)
    assert approval.entry_id is not None
    assert state_of(app_engine, payment.id) == "RETURNED"
    assert balance_of(app_engine, bank.account) == before
    assert status(app_engine, case_id) == "DECIDED"


def test_a_returned_payment_is_never_matched_later(
    app_engine: Engine, bank: Bank, today: date
) -> None:
    payment = waiting(app_engine, bank)
    batch = settle(app_engine, bank, [], today + timedelta(days=4))
    answer(
        app_engine,
        decide(
            app_engine, case_of(app_engine, batch, "MISSING_IN_SETTLEMENT"), Outcome.REVERSE_PAYMENT
        ).id,
    )
    late = settle(app_engine, bank, [row_for(payment)], today + timedelta(days=5))
    assert state_of(app_engine, payment.id) == "RETURNED"
    case_of(app_engine, late, "MISSING_INTERNALLY")  # the line names nothing usable


def test_an_approval_after_a_file_settled_the_payment_is_refused(
    app_engine: Engine, bank: Bank, today: date
) -> None:
    payment = waiting(app_engine, bank)
    batch = settle(app_engine, bank, [], today + timedelta(days=4))
    proposal = decide(
        app_engine, case_of(app_engine, batch, "MISSING_IN_SETTLEMENT"), Outcome.REVERSE_PAYMENT
    )
    settle(app_engine, bank, [row_for(payment)], today + timedelta(days=5))
    with pytest.raises(errors.PaymentNotOpenError):
        answer(app_engine, proposal.id)
    assert state_of(app_engine, payment.id) == "SETTLED"


def test_a_difference_needs_a_differences_account(
    admin_engine: Engine, app_engine: Engine, today: date
) -> None:
    with admin_engine.begin() as conn:
        bank = open_bank(conn)  # no differences account
    batch = settle(app_engine, bank, [Row("b-1", "IN", 55)], today)
    proposal = decide(
        app_engine, case_of(app_engine, batch, "MISSING_INTERNALLY"), Outcome.WRITE_OFF
    )
    with pytest.raises(errors.NoDifferenceAccountError):
        answer(app_engine, proposal.id)


def test_decisions_and_approvals_name_who_made_them_in_the_audit_log(
    app_engine: Engine, bank: Bank, today: date
) -> None:
    batch = settle(app_engine, bank, [Row("b-1", "IN", 55)], today)
    proposal = decide(
        app_engine, case_of(app_engine, batch, "MISSING_INTERNALLY"), Outcome.WRITE_OFF
    )
    approval = answer(app_engine, proposal.id)
    with app_engine.connect() as conn:
        logged = conn.execute(
            text(
                "SELECT table_name, actor FROM audit_log WHERE action = 'INSERT' AND "
                "((table_name = 'case_decision' AND row_id = :d) "
                " OR (table_name = 'case_approval' AND row_id = :a))"
            ),
            {"d": str(proposal.id), "a": str(approval.id)},
        ).all()
    assert sorted(logged) == [
        ("case_approval", f"tests:{CHECKER}"),
        ("case_decision", f"tests:{MAKER}"),
    ]
