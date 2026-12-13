"""Deciding cases (ADR-0009).

A label (FALSE_POSITIVE, CONFIRMED, ACKNOWLEDGED) is final at once. A proposal moves
money only when a second client approves it, and the approval does what the proposal
says in its own transaction. The database checks every step at insert or at commit, so a
mistake here fails the request rather than moving money wrongly.
"""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import Connection, Engine, Row, insert, select, text, update

from veriledger.audit import set_actor
from veriledger.cases.models import (
    MOVES_MONEY,
    CaseApproval,
    CaseDecision,
    Outcome,
    ReviewCase,
    Verdict,
)
from veriledger.intake.models import PaymentState, PaymentTransaction
from veriledger.ledger import errors
from veriledger.ledger.money import Money
from veriledger.ledger.service import (
    credit,
    debit,
    domain_errors,
    fingerprint_of,
    post_entry_in,
    require_identifiers,
    reverse_entry_in,
)
from veriledger.reconciliation.models import MatchMethod, SettlementMatch

SYSTEM_CLIENT = "system:cases"  # API keys cannot use the `system:` prefix
MAX_REASON = 1000

LOCK_ACCOUNT = text("SELECT settlement_lock_account(:account)")
# Everything an approval needs about its proposal, in one row.
PROPOSAL = text(
    "SELECT d.id, d.case_id, d.outcome, d.payment_id AS chosen, d.decided_by, "
    "       x.payment_id AS named, l.id AS line_id, l.direction, l.amount_minor AS line_minor, "
    "       b.account_id AS bank, b.currency, t.difference_account_id "
    "FROM case_decision d "
    "JOIN review_case c ON c.id = d.case_id "
    "LEFT JOIN reconciliation_exception x ON x.id = c.exception_id "
    "LEFT JOIN settlement_line l ON l.id = x.settlement_line_id "
    "LEFT JOIN settlement_batch b ON b.id = x.batch_id "
    "LEFT JOIN settlement_terms t ON t.account_id = b.account_id "
    "WHERE d.id = :decision"
)
ORIGINAL_ENTRY = text(
    "SELECT id FROM journal_entry WHERE transaction_id = :payment AND reverses_entry_id IS NULL"
)


@dataclass(frozen=True)
class Decision:
    id: int
    case_id: int
    outcome: Outcome
    payment_id: UUID | None
    replayed: bool


@dataclass(frozen=True)
class Approval:
    id: int
    decision_id: int
    verdict: Verdict
    entry_id: UUID | None
    replayed: bool


def _require_reason(reason: str) -> None:
    if not reason.strip() or len(reason) > MAX_REASON:
        raise ValueError(f"reason must be 1 to {MAX_REASON} characters and not blank")


def _stored_decision(engine: Engine, client_id: str, key: str, fingerprint: str) -> Decision | None:
    with engine.connect() as conn:
        row = conn.execute(
            select(CaseDecision).where(
                CaseDecision.decided_by == client_id, CaseDecision.idempotency_key == key
            )
        ).first()
    if row is None:
        return None
    if row.fingerprint != fingerprint:
        raise errors.IdempotencyConflictError
    return Decision(row.id, row.case_id, Outcome(row.outcome), row.payment_id, replayed=True)


def decide(
    engine: Engine,
    *,
    case_id: int,
    outcome: Outcome,
    payment_id: UUID | None,
    reason: str,
    client_id: str,
    idempotency_key: str,
    actor: str,
) -> Decision:
    """Label a case, or propose what to do about its money. `client_id` stands for the
    person deciding; the same key with the same request replays."""
    require_identifiers(client_id=client_id, idempotency_key=idempotency_key, actor=actor)
    _require_reason(reason)
    fingerprint = fingerprint_of(
        {
            "case_id": case_id,
            "outcome": outcome.value,
            "payment_id": None if payment_id is None else str(payment_id),
            "reason": reason,
        }
    )
    stored = _stored_decision(engine, client_id, idempotency_key, fingerprint)
    if stored is not None:
        return stored
    try:
        with domain_errors(), engine.begin() as conn:
            set_actor(conn, actor)
            if conn.execute(select(ReviewCase.id).where(ReviewCase.id == case_id)).first() is None:
                raise errors.CaseNotFoundError
            decision_id: int = conn.execute(
                insert(CaseDecision)
                .values(
                    case_id=case_id,
                    outcome=outcome,
                    payment_id=payment_id,
                    reason=reason,
                    decided_by=client_id,
                    idempotency_key=idempotency_key,
                    fingerprint=fingerprint,
                )
                .returning(CaseDecision.id)
            ).scalar_one()
    except errors.LedgerError:
        # The same request, sent twice at once: the second waited for the case's lock and
        # then found the case decided. It replays what the first one committed.
        stored = _stored_decision(engine, client_id, idempotency_key, fingerprint)
        if stored is not None:
            return stored
        raise
    return Decision(decision_id, case_id, outcome, payment_id, replayed=False)


def _stored_approval(engine: Engine, client_id: str, key: str, fingerprint: str) -> Approval | None:
    with engine.connect() as conn:
        row = conn.execute(
            select(CaseApproval).where(
                CaseApproval.approved_by == client_id, CaseApproval.idempotency_key == key
            )
        ).first()
    if row is None:
        return None
    if row.fingerprint != fingerprint:
        raise errors.IdempotencyConflictError
    return Approval(row.id, row.decision_id, Verdict(row.verdict), row.entry_id, replayed=True)


def answer(
    engine: Engine,
    *,
    decision_id: int,
    verdict: Verdict,
    reason: str,
    client_id: str,
    idempotency_key: str,
    actor: str,
) -> Approval:
    """Approve or reject a proposal, as a client other than its proposer. An approval
    moves the money in the same transaction."""
    require_identifiers(client_id=client_id, idempotency_key=idempotency_key, actor=actor)
    _require_reason(reason)
    fingerprint = fingerprint_of(
        {"decision_id": decision_id, "verdict": verdict.value, "reason": reason}
    )
    stored = _stored_approval(engine, client_id, idempotency_key, fingerprint)
    if stored is not None:
        return stored
    try:
        with domain_errors(), engine.begin() as conn:
            set_actor(conn, actor)
            proposal = conn.execute(PROPOSAL, {"decision": decision_id}).first()
            if proposal is None:
                raise errors.DecisionNotFoundError
            # The database checks these too. Checked first here, they come before any
            # error the money would raise.
            if Outcome(proposal.outcome) not in MOVES_MONEY:
                raise errors.NotAProposalError
            if proposal.decided_by == client_id:
                raise errors.SecondPersonRequiredError
            entry_id = None
            if verdict is Verdict.APPROVED:
                # Takes turns with reconciliation runs on the bank account, which settle
                # payments too. After the lock, statements see what a holder committed.
                conn.execute(LOCK_ACCOUNT, {"account": proposal.bank})
                answered = select(CaseApproval.id).where(CaseApproval.decision_id == decision_id)
                if conn.execute(answered).first() is not None:
                    raise errors.ProposalAnsweredError
                entry_id = _carry_out(conn, proposal, actor)
            approval_id: int = conn.execute(
                insert(CaseApproval)
                .values(
                    decision_id=decision_id,
                    case_id=proposal.case_id,
                    verdict=verdict,
                    reason=reason,
                    approved_by=client_id,
                    idempotency_key=idempotency_key,
                    fingerprint=fingerprint,
                    entry_id=entry_id,
                )
                .returning(CaseApproval.id)
            ).scalar_one()
    except errors.LedgerError:
        stored = _stored_approval(engine, client_id, idempotency_key, fingerprint)
        if stored is not None:
            return stored
        raise
    return Approval(approval_id, decision_id, verdict, entry_id, replayed=False)


def _payment_state(conn: Connection, payment_id: UUID) -> PaymentState:
    state: PaymentState = conn.execute(
        select(PaymentTransaction.state).where(PaymentTransaction.id == payment_id)
    ).scalar_one()
    return state


def _carry_out(conn: Connection, proposal: Row[Any], actor: str) -> UUID | None:
    """Do what the proposal says. Returns the entry it posted, if any."""
    outcome = Outcome(proposal.outcome)
    if outcome is Outcome.REVERSE_PAYMENT:
        if _payment_state(conn, proposal.named) is not PaymentState.AWAITING_SETTLEMENT:
            raise errors.PaymentNotOpenError
        original = conn.execute(ORIGINAL_ENTRY, {"payment": proposal.named}).scalar_one()
        reversal = reverse_entry_in(
            conn,
            client_id=SYSTEM_CLIENT,
            idempotency_key=f"case:{proposal.case_id}",
            actor=actor,
            entry_id=original,
            description=f"Case {proposal.case_id}: the bank never moved this payment",
        )
        _set_state(conn, proposal.named, PaymentState.RETURNED)
        return reversal.entry_id

    if outcome is Outcome.WRITE_OFF:
        # The whole line: money the bank moved that no payment accounts for.
        bank_debit = proposal.line_minor if proposal.direction == "IN" else -proposal.line_minor
        return _post_difference(conn, proposal, bank_debit, actor)

    # MATCH_PAYMENT: the line settles the chosen payment, and the difference between
    # what the bank moved and what the payment moved is posted.
    state = _payment_state(conn, proposal.chosen)
    if state not in (PaymentState.AWAITING_SETTLEMENT, PaymentState.MISMATCHED):
        raise errors.PaymentNotOpenError
    amount: int = conn.execute(
        select(PaymentTransaction.amount_minor).where(PaymentTransaction.id == proposal.chosen)
    ).scalar_one()
    if proposal.direction == "IN":
        bank_debit = proposal.line_minor - amount
    else:
        bank_debit = amount - proposal.line_minor
    entry_id = _post_difference(conn, proposal, bank_debit, actor)
    conn.execute(
        insert(SettlementMatch).values(
            settlement_line_id=proposal.line_id,
            payment_id=proposal.chosen,
            method=MatchMethod.MANUAL,
            fee_minor=0,
        )
    )
    _set_state(conn, proposal.chosen, PaymentState.SETTLED)
    return entry_id


def _post_difference(
    conn: Connection, proposal: Row[Any], bank_debit: int, actor: str
) -> UUID | None:
    """Move `bank_debit` (negative: a credit) between the bank and differences accounts."""
    if bank_debit == 0:
        return None
    if proposal.difference_account_id is None:
        raise errors.NoDifferenceAccountError
    money = Money(abs(bank_debit), proposal.currency)
    bank, differences = proposal.bank, proposal.difference_account_id
    lines = (
        [debit(bank, money), credit(differences, money)]
        if bank_debit > 0
        else [debit(differences, money), credit(bank, money)]
    )
    return post_entry_in(
        conn,
        client_id=SYSTEM_CLIENT,
        idempotency_key=f"case:{proposal.case_id}",
        actor=actor,
        description=f"Case {proposal.case_id}: settlement difference",
        lines=lines,
    ).entry_id


def _set_state(conn: Connection, payment_id: UUID, state: PaymentState) -> None:
    conn.execute(
        update(PaymentTransaction).where(PaymentTransaction.id == payment_id).values(state=state)
    )
