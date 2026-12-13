"""Decisions and approvals racing each other and reconciliation, interleaved
deterministically (ADR-0009). One session holds its transaction open; the other runs
through the service in a thread and must wait for it.

The case lock and its isolation guard only matter across sessions, so their "breaks
without it" tests commit a weakened `case_lock` and restore it in `finally`.
"""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from case_helpers import case_of, settle
from ledger_sql import check_function_without, credit, debit, post, wait_for
from settlement_sql import Bank, Row, awaiting, india_today, open_bank, row_for, settlement_file
from sqlalchemy import Connection, Engine, text

from veriledger.cases import service
from veriledger.cases.models import Outcome, Verdict
from veriledger.ledger import errors
from veriledger.reconciliation.service import import_batch, reconcile

CASE_LOCK = "case_lock(bigint)"


@pytest.fixture
def bank(admin_engine: Engine) -> Bank:
    with admin_engine.begin() as conn:
        return open_bank(conn, differences=True)


def someone_waits_for_a_lock(admin_engine: Engine) -> bool:
    query = text(
        "SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
        "AND datname = current_database())"
    )

    def waiting() -> bool:
        with admin_engine.connect() as conn:
            return bool(conn.execute(query).scalar())

    return wait_for(waiting)


def missing_line_case(engine: Engine, bank: Bank, amount: int = 55) -> int:
    with engine.connect() as conn:
        today = india_today(conn)
    batch = settle(engine, bank, [Row("b-1", "IN", amount)], today)
    return case_of(engine, batch, "MISSING_INTERNALLY")


def decide(engine: Engine, case_id: int, by: str, **kwargs: Any) -> service.Decision:
    return service.decide(
        engine,
        case_id=case_id,
        outcome=kwargs.get("outcome", Outcome.WRITE_OFF),
        payment_id=kwargs.get("payment_id"),
        reason="checked",
        client_id=by,
        idempotency_key=str(uuid4()),
        actor=by,
    )


def approve(engine: Engine, decision_id: int, by: str) -> service.Approval:
    return service.answer(
        engine,
        decision_id=decision_id,
        verdict=Verdict.APPROVED,
        reason="agreed",
        client_id=by,
        idempotency_key=str(uuid4()),
        actor=by,
    )


INSERT_DECISION = text(
    "INSERT INTO case_decision (case_id, outcome, reason, decided_by, idempotency_key, "
    "fingerprint) VALUES (:case, 'WRITE_OFF', 'checked', :by, gen_random_uuid()::text, "
    "repeat('a', 64)) RETURNING id"
)


def open_proposals(engine: Engine, case_id: int) -> int:
    with engine.connect() as conn:
        count: int = conn.execute(
            text(
                "SELECT count(*) FROM case_decision d WHERE d.case_id = :c AND NOT EXISTS "
                "(SELECT 1 FROM case_approval a WHERE a.decision_id = d.id)"
            ),
            {"c": case_id},
        ).scalar_one()
    return count


def while_held(
    app_engine: Engine,
    admin_engine: Engine,
    hold: Callable[[Connection], object],
    then: Callable[[], object],
    *,
    expect_wait: bool = True,
) -> object:
    """Run `hold` in a transaction left open while `then` runs in a thread, and commit
    it once `then` is waiting for a lock (or has finished, if it should not wait).
    Returns what `then` returned, or raises what it raised."""
    with ThreadPoolExecutor(max_workers=1) as pool, app_engine.connect() as first:
        with first.begin():
            hold(first)
            second = pool.submit(then)
            if expect_wait:
                assert someone_waits_for_a_lock(admin_engine)
            else:
                second.result(timeout=20)
        return second.result(timeout=20)


def test_a_second_proposal_waits_for_the_first_then_is_refused(
    app_engine: Engine, admin_engine: Engine, bank: Bank
) -> None:
    case_id = missing_line_case(app_engine, bank)
    with pytest.raises(errors.ProposalPendingError):
        while_held(
            app_engine,
            admin_engine,
            lambda conn: conn.execute(INSERT_DECISION, {"case": case_id, "by": "first"}),
            lambda: decide(app_engine, case_id, "second"),
        )
    assert open_proposals(app_engine, case_id) == 1


def test_without_the_case_lock_a_case_gets_two_proposals(
    app_engine: Engine, admin_engine: Engine, bank: Bank
) -> None:
    case_id = missing_line_case(app_engine, bank)
    with check_function_without(admin_engine, " FOR NO KEY UPDATE;", ";", CASE_LOCK):
        while_held(
            app_engine,
            admin_engine,
            lambda conn: conn.execute(INSERT_DECISION, {"case": case_id, "by": "first"}),
            lambda: decide(app_engine, case_id, "second"),
            expect_wait=False,  # nothing to wait for: each misses the other's proposal
        )
    assert open_proposals(app_engine, case_id) == 2


def test_without_the_isolation_guard_a_stale_snapshot_gets_a_second_proposal(
    app_engine: Engine, admin_engine: Engine, bank: Bank
) -> None:
    """A REPEATABLE READ snapshot taken before the first proposal committed still sees
    no proposal after it has the case's lock."""
    case_id = missing_line_case(app_engine, bank)
    without_guard = check_function_without(
        admin_engine, "<> 'read committed'", "= 'no such level'", CASE_LOCK
    )
    with (
        without_guard,
        app_engine.connect().execution_options(isolation_level="REPEATABLE READ") as stale,
        stale.begin(),
    ):
        stale.execute(text("SELECT 1 FROM review_case WHERE id = :c"), {"c": case_id})
        decide(app_engine, case_id, "first")  # commits after the snapshot was taken
        stale.execute(INSERT_DECISION, {"case": case_id, "by": "stale"})
    assert open_proposals(app_engine, case_id) == 2


def test_an_approval_racing_a_rejection_moves_no_money(
    app_engine: Engine, admin_engine: Engine, bank: Bank
) -> None:
    case_id = missing_line_case(app_engine, bank)
    proposal = decide(app_engine, case_id, "maker")
    reject = text(
        "INSERT INTO case_approval (decision_id, case_id, verdict, reason, approved_by, "
        "idempotency_key, fingerprint) VALUES (:d, :c, 'REJECTED', 'no', 'rejecter', 'k', "
        "repeat('b', 64))"
    )
    with pytest.raises(errors.ProposalAnsweredError):
        while_held(
            app_engine,
            admin_engine,
            lambda conn: conn.execute(reject, {"d": proposal.id, "c": case_id}),
            lambda: approve(app_engine, proposal.id, "approver"),
        )
    assert service_balance(app_engine, bank.difference_account) == 0


def test_two_approvals_of_one_proposal_take_turns_and_move_the_money_once(
    app_engine: Engine, admin_engine: Engine, bank: Bank
) -> None:
    case_id = missing_line_case(app_engine, bank)
    proposal = decide(app_engine, case_id, "maker")
    assert bank.difference_account is not None
    differences = bank.difference_account

    def approve_by_hand(conn: Connection) -> None:
        conn.execute(text("SELECT settlement_lock_account(:a)"), {"a": bank.account})
        entry = post(conn, [debit(bank.account, 55), credit(differences, 55)])
        conn.execute(
            text(
                "INSERT INTO case_approval (decision_id, case_id, verdict, reason, "
                "approved_by, idempotency_key, fingerprint, entry_id) VALUES (:d, :c, "
                "'APPROVED', 'ok', 'first', 'k', repeat('b', 64), :e)"
            ),
            {"d": proposal.id, "c": case_id, "e": entry},
        )

    with pytest.raises(errors.ProposalAnsweredError):
        while_held(
            app_engine,
            admin_engine,
            approve_by_hand,
            lambda: approve(app_engine, proposal.id, "second"),
        )
    assert service_balance(app_engine, differences) == -55


def test_an_approval_and_a_reconciliation_run_take_turns_on_the_bank_account(
    app_engine: Engine, admin_engine: Engine, bank: Bank
) -> None:
    """The run settles the payment first, so the approval that would have matched it by
    hand finds it settled and is refused. Nothing settles it twice."""
    with app_engine.begin() as conn:
        payment = awaiting(conn, bank, amount=10_000)
        today = india_today(conn)
    case_id = missing_line_case(app_engine, bank, amount=9_990)
    proposal = decide(
        app_engine, case_id, "maker", outcome=Outcome.MATCH_PAYMENT, payment_id=payment.id
    )
    batch = import_batch(
        app_engine,
        account_id=bank.account,
        batch_ref="race",
        value_date=today + timedelta(days=1),
        data=settlement_file([row_for(payment)]),
        actor="ops:tests",
    ).batch_id
    with pytest.raises(errors.PaymentNotOpenError):
        while_held(
            app_engine,
            admin_engine,
            lambda conn: reconcile(conn, batch),
            lambda: approve(app_engine, proposal.id, "checker"),
        )
    with app_engine.connect() as conn:
        matches = (
            conn.execute(
                text("SELECT method FROM settlement_match WHERE payment_id = :p"), {"p": payment.id}
            )
            .scalars()
            .all()
        )
    assert matches == ["EXACT"]


def service_balance(engine: Engine, account: UUID | None) -> int:
    assert account is not None
    with engine.connect() as conn:
        value: int = conn.execute(
            text("SELECT balance_minor FROM v_account_balance WHERE account_id = :a"),
            {"a": account},
        ).scalar_one()
    return value


def test_one_key_sent_at_once_for_two_cases_is_a_conflict_not_a_crash(
    app_engine: Engine, admin_engine: Engine, bank: Bank
) -> None:
    """Both requests pass the look for a stored decision; the second then waits on the
    key's unique index, and must come out as the key's conflict."""
    first_case, second_case = (
        missing_line_case(app_engine, bank),
        missing_line_case(app_engine, bank),
    )

    def hold(conn: Connection) -> None:
        conn.execute(
            text(
                "INSERT INTO case_decision (case_id, outcome, reason, decided_by, "
                "idempotency_key, fingerprint) VALUES (:case, 'WRITE_OFF', 'checked', "
                "'ops-a', 'same-key', repeat('a', 64))"
            ),
            {"case": first_case},
        )

    def then() -> object:
        return service.decide(
            app_engine,
            case_id=second_case,
            outcome=Outcome.WRITE_OFF,
            payment_id=None,
            reason="checked",
            client_id="ops-a",
            idempotency_key="same-key",
            actor="ops-a",
        )

    with pytest.raises(errors.IdempotencyConflictError):
        while_held(app_engine, admin_engine, hold, then)


def test_one_key_sent_at_once_for_two_approvals_is_a_conflict_not_a_crash(
    app_engine: Engine, admin_engine: Engine, bank: Bank
) -> None:
    first = decide(app_engine, missing_line_case(app_engine, bank), "ops-a").id
    second = decide(app_engine, missing_line_case(app_engine, bank), "ops-a").id

    def hold(conn: Connection) -> None:
        conn.execute(
            text(
                "INSERT INTO case_approval (decision_id, case_id, verdict, reason, "
                "approved_by, idempotency_key, fingerprint) SELECT id, case_id, 'REJECTED', "
                "'no', 'ops-b', 'same-key', repeat('a', 64) FROM case_decision WHERE id = :d"
            ),
            {"d": first},
        )

    def then() -> object:
        return service.answer(
            app_engine,
            decision_id=second,
            verdict=Verdict.REJECTED,
            reason="no",
            client_id="ops-b",
            idempotency_key="same-key",
            actor="ops-b",
        )

    with pytest.raises(errors.IdempotencyConflictError):
        while_held(app_engine, admin_engine, hold, then)
