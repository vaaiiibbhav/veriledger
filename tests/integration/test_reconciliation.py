"""Importing settlement files and matching them to payments (ADR-0008)."""

from datetime import date, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from ledger_sql import Payment
from settlement_sql import (
    Bank,
    Row,
    awaiting,
    bank_payment,
    india_today,
    open_bank,
    row_for,
    settlement_file,
)
from sqlalchemy import Engine, text

from veriledger.ledger import errors, service
from veriledger.ledger.models import AccountType
from veriledger.ledger.service import domain_errors
from veriledger.reconciliation.parsing import SettlementFileError
from veriledger.reconciliation.service import ImportResult, import_batch, reconcile


@pytest.fixture
def today(app_engine: Engine) -> date:
    with app_engine.connect() as conn:
        return india_today(conn)


def waiting(engine: Engine, bank: Bank, direction: str = "IN", amount: int = 10_000) -> Payment:
    with engine.begin() as conn:
        return awaiting(conn, bank, direction, amount)


def imported(
    engine: Engine,
    bank: Bank,
    rows: list[Row],
    value_date: date,
    batch_ref: str | None = None,
) -> ImportResult:
    return import_batch(
        engine,
        account_id=bank.account,
        batch_ref=batch_ref or f"batch-{uuid4()}",
        value_date=value_date,
        data=settlement_file(rows),
        actor="ops:tests",
    )


def run(engine: Engine, batch_id: UUID) -> None:
    with domain_errors(), engine.begin() as conn:
        reconcile(conn, batch_id)


def settle(engine: Engine, bank: Bank, rows: list[Row], value_date: date) -> UUID:
    batch_id = imported(engine, bank, rows, value_date).batch_id
    run(engine, batch_id)
    return batch_id


def matches(engine: Engine, batch_id: UUID) -> dict[str, tuple[UUID, str, int]]:
    """bank_ref -> (payment, method, fee)"""
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT l.bank_ref, m.payment_id, m.method, m.fee_minor FROM settlement_match m "
                "JOIN settlement_line l ON l.id = m.settlement_line_id WHERE l.batch_id = :id"
            ),
            {"id": batch_id},
        ).all()
    return {r.bank_ref: (r.payment_id, r.method, r.fee_minor) for r in rows}


def exceptions(engine: Engine, batch_id: UUID) -> list[tuple[str, str | None, UUID | None]]:
    """(kind, bank_ref, payment), sorted"""
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT x.kind, l.bank_ref, x.payment_id FROM reconciliation_exception x "
                "LEFT JOIN settlement_line l ON l.id = x.settlement_line_id "
                "WHERE x.batch_id = :id"
            ),
            {"id": batch_id},
        ).all()
    return sorted((r.kind, r.bank_ref, r.payment_id) for r in rows)


def evidence(engine: Engine, batch_id: UUID, kind: str) -> dict[str, Any]:
    with engine.connect() as conn:
        found: dict[str, Any] = conn.execute(
            text(
                "SELECT evidence FROM reconciliation_exception WHERE batch_id = :id AND kind = :k"
            ),
            {"id": batch_id, "k": kind},
        ).scalar_one()
    return found


def state_of(engine: Engine, payment: Payment) -> str:
    with engine.connect() as conn:
        state: str = conn.execute(
            text("SELECT state FROM payment_transaction WHERE id = :id"), {"id": payment.id}
        ).scalar_one()
    return state


def count(engine: Engine, table: str, batch_id: UUID) -> int:
    column = "id" if table == "settlement_batch" else "batch_id"
    with engine.connect() as conn:
        n: int = conn.execute(
            text(f"SELECT count(*) FROM {table} WHERE {column} = :id"),  # noqa: S608 literal table
            {"id": batch_id},
        ).scalar_one()
    return n


# --- importing ---------------------------------------------------------------------


def test_an_import_stores_the_batch_and_its_lines(
    app_engine: Engine, bank: Bank, today: date
) -> None:
    result = imported(app_engine, bank, [Row("b-1", "IN", 500), Row("b-2", "OUT", 200)], today)
    assert result.created
    assert count(app_engine, "settlement_line", result.batch_id) == 2
    with app_engine.connect() as conn:
        batch = conn.execute(
            text("SELECT line_count, net_minor, actor FROM settlement_batch WHERE id = :id"),
            {"id": result.batch_id},
        ).one()
    assert tuple(batch) == (2, 300, "ops:tests")


def test_importing_the_same_file_again_does_nothing(
    app_engine: Engine, bank: Bank, today: date
) -> None:
    rows = [Row("b-1", "IN", 500)]
    first = imported(app_engine, bank, rows, today, batch_ref="same")
    again = imported(app_engine, bank, rows, today, batch_ref="same")
    assert (again.batch_id, again.created) == (first.batch_id, False)
    assert count(app_engine, "settlement_line", first.batch_id) == 1


def test_the_same_batch_reference_with_other_content_is_refused(
    app_engine: Engine, bank: Bank, today: date
) -> None:
    imported(app_engine, bank, [Row("b-1", "IN", 500)], today, batch_ref="same")
    with pytest.raises(errors.SettlementBatchConflictError):
        imported(app_engine, bank, [Row("b-1", "IN", 501)], today, batch_ref="same")


def test_a_bad_file_stores_nothing(app_engine: Engine, bank: Bank, today: date) -> None:
    with pytest.raises(SettlementFileError):
        import_batch(
            app_engine,
            account_id=bank.account,
            batch_ref="bad",
            value_date=today,
            data=b"not,a,settlement,file\n",
            actor="ops:tests",
        )
    with app_engine.connect() as conn:
        stored = conn.execute(
            text("SELECT count(*) FROM settlement_batch WHERE account_id = :id"),
            {"id": bank.account},
        ).scalar_one()
    assert stored == 0


def test_an_account_without_settlement_terms_takes_no_file(app_engine: Engine, today: date) -> None:
    internal = service.open_account(
        app_engine,
        code=f"T-{uuid4()}",
        name="internal",
        account_type=AccountType.ASSET,
        currency="INR",
    )
    with pytest.raises(errors.NoSettlementTermsError):
        imported(app_engine, Bank(internal, internal), [], today)


def test_a_batch_dated_before_an_imported_one_is_refused(
    app_engine: Engine, bank: Bank, today: date
) -> None:
    imported(app_engine, bank, [], today)
    with pytest.raises(errors.SettlementBatchOutOfOrderError):
        imported(app_engine, bank, [], today - timedelta(days=1))


# --- matching ----------------------------------------------------------------------


@pytest.mark.parametrize("direction", ["IN", "OUT"])
def test_a_line_naming_its_payment_with_the_same_amount_settles_it(
    app_engine: Engine, bank: Bank, today: date, direction: str
) -> None:
    payment = waiting(app_engine, bank, direction)
    line = row_for(payment, direction)
    batch = settle(app_engine, bank, [line], today)
    assert matches(app_engine, batch) == {line.bank_ref: (payment.id, "EXACT", 0)}
    assert exceptions(app_engine, batch) == []
    assert state_of(app_engine, payment) == "SETTLED"


@pytest.mark.parametrize(("direction", "line_amount"), [("IN", 9_980), ("OUT", 10_020)])
def test_a_fee_within_tolerance_settles_and_is_posted(
    app_engine: Engine, bank: Bank, today: date, direction: str, line_amount: int
) -> None:
    payment = waiting(app_engine, bank, direction)
    before = service.balance(app_engine, bank.fee_account)
    line = row_for(payment, direction, line_amount)
    batch = settle(app_engine, bank, [line], today)
    assert matches(app_engine, batch) == {line.bank_ref: (payment.id, "FEE", 20)}
    assert state_of(app_engine, payment) == "SETTLED"
    assert service.balance(app_engine, bank.fee_account).amount_minor == before.amount_minor + 20


@pytest.mark.parametrize(
    ("direction", "line_amount"),
    [("IN", 9_400), ("IN", 10_001), ("OUT", 9_999), ("OUT", 10_600)],
    ids=["IN fee over tolerance", "IN in our favour", "OUT in our favour", "OUT over"],
)
def test_any_other_difference_is_an_amount_mismatch(
    app_engine: Engine, bank: Bank, today: date, direction: str, line_amount: int
) -> None:
    payment = waiting(app_engine, bank, direction)
    line = row_for(payment, direction, line_amount)
    batch = settle(app_engine, bank, [line], today)
    assert matches(app_engine, batch) == {}
    assert exceptions(app_engine, batch) == [("AMOUNT_MISMATCH", line.bank_ref, payment.id)]
    assert state_of(app_engine, payment) == "MISMATCHED"
    assert evidence(app_engine, batch, "AMOUNT_MISMATCH") == {
        "expected_minor": 10_000,
        "received_minor": line_amount,
        "fee_tolerance_minor": 500,
    }


def test_the_lowest_line_naming_a_payment_decides_and_the_rest_are_duplicates(
    app_engine: Engine, bank: Bank, today: date
) -> None:
    payment = waiting(app_engine, bank)
    first, second = row_for(payment), row_for(payment, amount=9_990)
    batch = settle(app_engine, bank, [first, second], today)
    assert matches(app_engine, batch) == {first.bank_ref: (payment.id, "EXACT", 0)}
    assert exceptions(app_engine, batch) == [("DUPLICATE_SETTLEMENT", second.bank_ref, payment.id)]


def test_a_line_naming_a_payment_settled_by_an_earlier_batch_is_a_duplicate(
    app_engine: Engine, bank: Bank, today: date
) -> None:
    payment = waiting(app_engine, bank)
    settle(app_engine, bank, [row_for(payment)], today)
    again = row_for(payment)
    batch = settle(app_engine, bank, [again], today)
    assert exceptions(app_engine, batch) == [("DUPLICATE_SETTLEMENT", again.bank_ref, payment.id)]


def test_an_unreferenced_line_with_one_candidate_settles_it(
    app_engine: Engine, bank: Bank, today: date
) -> None:
    payment = waiting(app_engine, bank, amount=4_321)
    line = Row("b-1", "IN", 4_321)
    batch = settle(app_engine, bank, [line], today + timedelta(days=1))
    assert matches(app_engine, batch) == {"b-1": (payment.id, "UNREFERENCED", 0)}
    assert state_of(app_engine, payment) == "SETTLED"


def test_a_line_naming_nothing_usable_is_matched_like_an_unreferenced_one(
    app_engine: Engine, bank: Bank, today: date
) -> None:
    payment = waiting(app_engine, bank, amount=4_321)
    batch = settle(app_engine, bank, [Row("b-1", "IN", 4_321, "INV-42")], today)
    assert matches(app_engine, batch) == {"b-1": (payment.id, "UNREFERENCED", 0)}


def test_an_unreferenced_line_with_two_candidates_is_ambiguous(
    app_engine: Engine, bank: Bank, today: date
) -> None:
    one, two = waiting(app_engine, bank, amount=777), waiting(app_engine, bank, amount=777)
    batch = settle(app_engine, bank, [Row("b-1", "IN", 777)], today)
    assert matches(app_engine, batch) == {}
    assert exceptions(app_engine, batch) == [("AMBIGUOUS_MATCH", "b-1", None)]
    assert evidence(app_engine, batch, "AMBIGUOUS_MATCH") == {
        "candidates": sorted([str(one.id), str(two.id)])
    }
    assert {state_of(app_engine, one), state_of(app_engine, two)} == {"AWAITING_SETTLEMENT"}


def test_two_unreferenced_lines_for_one_candidate_are_both_ambiguous(
    app_engine: Engine, bank: Bank, today: date
) -> None:
    payment = waiting(app_engine, bank, amount=777)
    batch = settle(app_engine, bank, [Row("b-1", "IN", 777), Row("b-2", "IN", 777)], today)
    assert exceptions(app_engine, batch) == [
        ("AMBIGUOUS_MATCH", "b-1", None),
        ("AMBIGUOUS_MATCH", "b-2", None),
    ]
    assert state_of(app_engine, payment) == "AWAITING_SETTLEMENT"


def test_an_unreferenced_candidate_must_be_posted_within_a_day_of_the_value_date(
    app_engine: Engine, bank: Bank, today: date
) -> None:
    payment = waiting(app_engine, bank, amount=777)
    batch = settle(app_engine, bank, [Row("b-1", "IN", 777)], today + timedelta(days=2))
    assert exceptions(app_engine, batch) == [("MISSING_INTERNALLY", "b-1", None)]
    assert state_of(app_engine, payment) == "AWAITING_SETTLEMENT"


def test_a_line_with_no_candidate_is_missing_internally(
    app_engine: Engine, bank: Bank, today: date
) -> None:
    batch = settle(app_engine, bank, [Row("b-1", "OUT", 55)], today)
    assert exceptions(app_engine, batch) == [("MISSING_INTERNALLY", "b-1", None)]


def test_a_reversed_payment_is_not_matched(app_engine: Engine, bank: Bank, today: date) -> None:
    payment = waiting(app_engine, bank)
    with app_engine.connect() as conn:
        entry = conn.execute(
            text("SELECT id FROM journal_entry WHERE transaction_id = :id"), {"id": payment.id}
        ).scalar_one()
    service.reverse_entry(
        app_engine,
        client_id="tests",
        idempotency_key=f"reverse-{entry}",
        actor="tests",
        entry_id=entry,
        description="reversed",
    )
    line = row_for(payment)
    batch = settle(app_engine, bank, [line], today)
    assert exceptions(app_engine, batch) == [("MISSING_INTERNALLY", line.bank_ref, None)]


def test_a_match_long_after_its_payment_is_also_late(
    app_engine: Engine, bank: Bank, today: date
) -> None:
    payment = waiting(app_engine, bank)
    line = row_for(payment)
    batch = settle(app_engine, bank, [line], today + timedelta(days=5))  # the window is 3 days
    assert matches(app_engine, batch) == {line.bank_ref: (payment.id, "EXACT", 0)}
    assert exceptions(app_engine, batch) == [("LATE_SETTLEMENT", line.bank_ref, payment.id)]
    assert evidence(app_engine, batch, "LATE_SETTLEMENT") == {
        "paid_on": today.isoformat(),
        "value_date": (today + timedelta(days=5)).isoformat(),
        "settle_within_days": 3,
    }


def test_a_payment_unsettled_past_its_window_is_missing_once(
    app_engine: Engine, bank: Bank, today: date
) -> None:
    payment = waiting(app_engine, bank)
    first = settle(app_engine, bank, [], today + timedelta(days=3))
    assert exceptions(app_engine, first) == []  # three days is still within the window
    second = settle(app_engine, bank, [], today + timedelta(days=4))
    assert exceptions(app_engine, second) == [("MISSING_IN_SETTLEMENT", None, payment.id)]
    third = settle(app_engine, bank, [], today + timedelta(days=5))
    assert exceptions(app_engine, third) == []
    assert state_of(app_engine, payment) == "AWAITING_SETTLEMENT"


def test_a_missing_payment_can_still_settle_late(
    app_engine: Engine, bank: Bank, today: date
) -> None:
    payment = waiting(app_engine, bank)
    settle(app_engine, bank, [], today + timedelta(days=4))
    line = row_for(payment)
    batch = settle(app_engine, bank, [line], today + timedelta(days=6))
    assert exceptions(app_engine, batch) == [("LATE_SETTLEMENT", line.bank_ref, payment.id)]
    assert state_of(app_engine, payment) == "SETTLED"


def test_only_this_accounts_payments_are_candidates(
    admin_engine: Engine, app_engine: Engine, bank: Bank, today: date
) -> None:
    with admin_engine.begin() as conn:
        other = open_bank(conn)
    elsewhere = waiting(app_engine, other, amount=777)
    batch = settle(app_engine, bank, [row_for(elsewhere), Row("b-2", "IN", 777)], today)
    assert [kind for kind, _, _ in exceptions(app_engine, batch)] == ["MISSING_INTERNALLY"] * 2
    assert state_of(app_engine, elsewhere) == "AWAITING_SETTLEMENT"


def test_a_run_waits_while_a_payment_from_before_the_value_date_is_unposted(
    app_engine: Engine, bank: Bank, today: date
) -> None:
    with app_engine.begin() as conn:
        bank_payment(conn, bank)  # accepted today, not posted yet
    batch = imported(app_engine, bank, [], today).batch_id
    with pytest.raises(errors.SettlementNotReadyError):
        run(app_engine, batch)
    assert count(app_engine, "reconciliation_run", batch) == 0


def test_a_payment_accepted_after_the_value_date_does_not_hold_a_run_up(
    app_engine: Engine, bank: Bank, today: date
) -> None:
    with app_engine.begin() as conn:
        bank_payment(conn, bank)
    batch = settle(app_engine, bank, [], today - timedelta(days=1))
    assert count(app_engine, "reconciliation_run", batch) == 1


def test_a_batch_is_reconciled_once(app_engine: Engine, bank: Bank, today: date) -> None:
    payment = waiting(app_engine, bank)
    batch = settle(app_engine, bank, [row_for(payment), Row("b-2", "IN", 1)], today)
    run(app_engine, batch)  # a redelivered event
    assert len(matches(app_engine, batch)) == 1
    assert len(exceptions(app_engine, batch)) == 1
    assert count(app_engine, "reconciliation_run", batch) == 1


def test_the_bank_account_moves_by_the_files_net_total_for_matched_lines(
    app_engine: Engine, bank: Bank, today: date
) -> None:
    exact = waiting(app_engine, bank, "IN", 10_000)
    fee_in = waiting(app_engine, bank, "IN", 5_000)
    fee_out = waiting(app_engine, bank, "OUT", 3_000)
    before = service.balance(app_engine, bank.account).amount_minor
    rows = [row_for(exact), row_for(fee_in, amount=4_990), row_for(fee_out, "OUT", 3_015)]
    settle(app_engine, bank, rows, today)
    after = service.balance(app_engine, bank.account).amount_minor
    payments_net = 10_000 + 5_000 - 3_000  # already in `before`; the run posts the fees
    file_net = 10_000 + 4_990 - 3_015
    assert after - (before - payments_net) == file_net
