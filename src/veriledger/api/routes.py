"""The /v1 routes. Request bodies are untrusted: strict types, bounded strings, and no
unknown fields."""

import logging
from collections.abc import Callable
from enum import StrEnum
from typing import Annotated, Any, Self
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Path, Query, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import Engine, select, text

from veriledger.api.auth import Caller, authenticate
from veriledger.api.problems import ProblemError
from veriledger.audit import AuditLog
from veriledger.cases import service as cases
from veriledger.cases.models import MOVES_MONEY, CaseApproval, CaseDecision, Outcome, Verdict
from veriledger.intake.models import PaymentKind, PaymentTransaction
from veriledger.intake.service import PaymentRequest, submit_payment
from veriledger.ledger import errors, service
from veriledger.ledger.models import Account, JournalEntry, JournalLine
from veriledger.ledger.money import MAX_AMOUNT_MINOR, Money
from veriledger.risk.models import Anomaly, RuleCode

log = logging.getLogger(__name__)
router = APIRouter(prefix="/v1")

_BIGINT_MAX = 2**63 - 1
_bearer = HTTPBearer(auto_error=False)


def _require(scope: str) -> Callable[..., Caller]:
    def dependency(
        request: Request,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    ) -> Caller:
        engine: Engine = request.app.state.engine
        caller = authenticate(engine, credentials.credentials) if credentials else None
        if caller is None:
            raise ProblemError(
                401,
                "UNAUTHENTICATED",
                "a valid API key is required",
                {"WWW-Authenticate": "Bearer"},
            )
        if scope not in caller.scopes:
            raise ProblemError(403, "FORBIDDEN", f"this key lacks the {scope} scope")
        return caller

    return dependency


Reader = Annotated[Caller, Depends(_require("read"))]
Writer = Annotated[Caller, Depends(_require("transactions:write"))]
CaseReader = Annotated[Caller, Depends(_require("cases:read"))]
CaseWriter = Annotated[Caller, Depends(_require("cases:write"))]


def _printable(value: str) -> str:
    # Also refuses NUL and lone surrogates, which PostgreSQL cannot store.
    if not value.isprintable():
        raise ValueError("must be printable text on one line")
    return value


def _not_blank(value: str) -> str:
    if not value.strip():
        raise ValueError("must not be blank")
    return value


Name = Annotated[
    str, Field(strict=True, max_length=255), AfterValidator(_printable), AfterValidator(_not_blank)
]
Reason = Annotated[
    str,
    Field(strict=True, max_length=cases.MAX_REASON),
    AfterValidator(_printable),
    AfterValidator(_not_blank),
]


class Submission(BaseModel):
    model_config = ConfigDict(extra="forbid")

    external_ref: Name
    kind: PaymentKind
    debit_account_id: UUID
    credit_account_id: UUID
    # Integer minor units: floats, strings and booleans are refused, not converted.
    amount_minor: Annotated[int, Field(strict=True, gt=0, le=MAX_AMOUNT_MINOR)]
    currency: Annotated[str, Field(strict=True, pattern=r"^[A-Z]{3}$")]
    counterparty_ref: Name | None = None
    description: Annotated[str, Field(strict=True, max_length=1000), AfterValidator(_printable)] = (
        ""
    )

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.debit_account_id == self.credit_account_id:
            raise ValueError("the two accounts must differ")
        if self.kind is PaymentKind.PAYOUT and self.counterparty_ref is None:
            raise ValueError("a payout needs a counterparty_ref")
        return self


@router.post("/transactions", status_code=202)
def submit(
    body: Submission,
    idempotency_key: Annotated[Name, Header(alias="Idempotency-Key")],
    caller: Writer,
    request: Request,
    response: Response,
) -> dict[str, Any]:
    """Accept a payment. It is posted later; a replay shows how far it has come."""
    engine: Engine = request.app.state.engine
    result = submit_payment(
        engine,
        client_id=caller.client_id,
        idempotency_key=idempotency_key,
        actor=f"api-key:{caller.key_id}",
        request=PaymentRequest(
            external_ref=body.external_ref,
            kind=body.kind,
            debit_account_id=body.debit_account_id,
            credit_account_id=body.credit_account_id,
            money=Money(body.amount_minor, body.currency),
            counterparty_ref=body.counterparty_ref,
            description=body.description,
        ),
    )
    with engine.connect() as conn:
        state = conn.execute(
            select(PaymentTransaction.state).where(PaymentTransaction.id == result.payment_id)
        ).scalar_one()
    log.info("payment %s accepted, replayed=%s", result.payment_id, result.replayed)
    response.headers["Location"] = f"/v1/transactions/{result.payment_id}"
    return {"id": result.payment_id, "state": state}


@router.get("/transactions/{payment_id}")
def transaction(payment_id: UUID, caller: Reader, request: Request) -> dict[str, Any]:
    engine: Engine = request.app.state.engine
    # One snapshot, so the state, the entry and the history agree with each other.
    with engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
        payment = conn.execute(
            select(PaymentTransaction.__table__).where(
                PaymentTransaction.id == payment_id,
                # Another client's payment looks exactly like a missing one.
                PaymentTransaction.client_id == caller.client_id,
            )
        ).first()
        if payment is None:
            raise ProblemError(404, "NOT_FOUND", "payment not found")
        entry_id = conn.execute(
            select(JournalEntry.id).where(
                JournalEntry.transaction_id == payment_id,
                JournalEntry.reverses_entry_id.is_(None),
            )
        ).scalar()
        history = conn.execute(
            select(AuditLog.after, AuditLog.occurred_at)
            .where(
                AuditLog.table_name == PaymentTransaction.__tablename__,
                AuditLog.row_id == str(payment_id),
            )
            .order_by(AuditLog.id)
        ).all()
    shown = (
        "id",
        "external_ref",
        "kind",
        "state",
        "error_code",
        "debit_account_id",
        "credit_account_id",
        "amount_minor",
        "currency",
        "counterparty_ref",
        "description",
        "created_at",
    )
    return {name: getattr(payment, name) for name in shown} | {
        "entry_id": entry_id,
        "history": [{"state": row.after["state"], "at": row.occurred_at} for row in history],
    }


@router.get("/accounts/{account_id}/balance")
def account_balance(account_id: UUID, _: Reader, request: Request) -> dict[str, Any]:
    money = service.balance(request.app.state.engine, account_id)
    return {
        "account_id": account_id,
        "currency": money.currency,
        "balance_minor": money.amount_minor,
    }


@router.get("/risk/signals")
def risk_signals(
    _: Reader,
    request: Request,
    rule: RuleCode | None = None,
    payment_id: UUID | None = None,
    after: Annotated[int, Query(ge=0, le=_BIGINT_MAX)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    """Risk flags in id order, a page at a time. A flag is for a person to check: nothing
    acts on it. Ids are assigned when a flag is written, not when it commits, so a
    reader that follows the newest flags can miss one that committed late."""
    engine: Engine = request.app.state.engine
    query = (
        select(Anomaly.__table__, JournalEntry.transaction_id.label("payment_id"))
        .join(JournalEntry, JournalEntry.id == Anomaly.entry_id)
        .where(Anomaly.id > after)
        .order_by(Anomaly.id)
        .limit(limit + 1)  # one extra row says whether another page exists
    )
    if rule is not None:
        query = query.where(Anomaly.rule_code == rule)
    if payment_id is not None:
        query = query.where(JournalEntry.transaction_id == payment_id)
    with engine.connect() as conn:
        rows = conn.execute(query).all()
    page = rows[:limit]
    shown = (
        "id",
        "source",
        "rule_code",
        "rule_version",
        "anomaly_score",
        "entry_id",
        "payment_id",
        "related_entry_id",
        "evidence",
        "detected_at",
    )
    return {
        "signals": [{name: getattr(row, name) for name in shown} for row in page],
        "next_after": page[-1].id if len(rows) > limit else None,
    }


@router.get("/accounts/{account_id}/ledger")
def account_ledger(
    account_id: UUID,
    _: Reader,
    request: Request,
    after: Annotated[int, Query(ge=0, le=_BIGINT_MAX)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    """The account's lines in line-id order, a page at a time. Ids are assigned when a
    line is written, not when it commits, so a reader that follows the newest lines can
    miss one that committed late."""
    engine: Engine = request.app.state.engine
    with engine.connect() as conn:
        if conn.execute(select(Account.id).where(Account.id == account_id)).first() is None:
            raise errors.AccountNotFoundError
        rows = conn.execute(
            select(
                JournalLine.id,
                JournalLine.entry_id,
                JournalLine.direction,
                JournalLine.amount_minor,
                JournalLine.currency,
                JournalEntry.posted_at,
                JournalEntry.description,
            )
            .join(JournalEntry, JournalEntry.id == JournalLine.entry_id)
            .where(JournalLine.account_id == account_id, JournalLine.id > after)
            .order_by(JournalLine.id)
            .limit(limit + 1)  # one extra row says whether another page exists
        ).all()
    page = rows[:limit]
    return {
        "lines": [
            {
                "line_id": row.id,
                "entry_id": row.entry_id,
                "direction": row.direction,
                "amount_minor": row.amount_minor,
                "currency": row.currency,
                "posted_at": row.posted_at,
                "description": row.description,
            }
            for row in page
        ],
        "next_after": page[-1].id if len(rows) > limit else None,
    }


# --- cases (ADR-0009) ------------------------------------------------------------------

CASE_LIST = text(
    "SELECT case_id, kind, status, payment_id, anomaly_id, exception_id, decision_id, "
    "opened_at FROM review_case_status "
    "WHERE case_id > :after AND (CAST(:status AS text) IS NULL OR status = :status) "
    "AND (CAST(:kind AS text) IS NULL OR kind = :kind) "
    "AND (CAST(:payment AS uuid) IS NULL OR payment_id = :payment) "
    "ORDER BY case_id LIMIT :limit"
)
CASE_FLAG = text(
    "SELECT f.source, f.rule_code, f.rule_version, f.anomaly_score, f.entry_id, "
    "f.related_entry_id, f.evidence, f.detected_at FROM reconciliation_anomalies f "
    "WHERE f.id = :id"
)
CASE_EXCEPTION = text(
    "SELECT x.kind, x.batch_id, b.account_id, b.batch_ref, b.value_date, x.evidence, "
    "x.raised_at, l.id AS line_id, l.bank_ref, l.our_reference, l.direction, "
    "l.amount_minor, b.currency FROM reconciliation_exception x "
    "JOIN settlement_batch b ON b.id = x.batch_id "
    "LEFT JOIN settlement_line l ON l.id = x.settlement_line_id WHERE x.id = :id"
)
OTHER_CASES = text(
    "SELECT case_id FROM review_case_status WHERE payment_id = :payment AND case_id <> :id "
    "ORDER BY case_id"
)


class CaseStatus(StrEnum):
    OPEN = "OPEN"
    DECIDED = "DECIDED"
    SETTLED = "SETTLED"  # a missing payment that a later file settled


class CaseKind(StrEnum):
    RISK_FLAG = "RISK_FLAG"
    MISSING_INTERNALLY = "MISSING_INTERNALLY"
    AMBIGUOUS_MATCH = "AMBIGUOUS_MATCH"
    AMOUNT_MISMATCH = "AMOUNT_MISMATCH"
    DUPLICATE_SETTLEMENT = "DUPLICATE_SETTLEMENT"
    LATE_SETTLEMENT = "LATE_SETTLEMENT"
    MISSING_IN_SETTLEMENT = "MISSING_IN_SETTLEMENT"


@router.get("/cases")
def list_cases(
    _: CaseReader,
    request: Request,
    status: CaseStatus | None = None,
    kind: CaseKind | None = None,
    payment_id: UUID | None = None,
    after: Annotated[int, Query(ge=0, le=_BIGINT_MAX)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    """Cases in id order, a page at a time. Every risk flag and every reconciliation
    exception has one. Ids are assigned when a case opens, not when it commits, so a
    reader that follows the newest cases can miss one that committed late."""
    engine: Engine = request.app.state.engine
    params = {
        "after": after,
        "status": None if status is None else status.value,
        "kind": None if kind is None else kind.value,
        "payment": payment_id,
        "limit": limit + 1,  # one extra row says whether another page exists
    }
    with engine.connect() as conn:
        rows = conn.execute(CASE_LIST, params).all()
    page = rows[:limit]
    return {
        "cases": [row._asdict() for row in page],
        "next_after": page[-1].case_id if len(rows) > limit else None,
    }


@router.get("/cases/{case_id}")
def case(
    case_id: Annotated[int, Path(ge=1, le=_BIGINT_MAX)], _: CaseReader, request: Request
) -> dict[str, Any]:
    """A case with its subject's evidence, its decisions and their approvals, and the
    other cases on the same payment."""
    engine: Engine = request.app.state.engine
    # One snapshot, so the status, the decisions and the subject agree with each other.
    with engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
        found = conn.execute(
            text("SELECT * FROM review_case_status WHERE case_id = :id"), {"id": case_id}
        ).first()
        if found is None:
            raise errors.CaseNotFoundError
        if found.anomaly_id is not None:
            subject = conn.execute(CASE_FLAG, {"id": found.anomaly_id}).one()._asdict()
        else:
            subject = conn.execute(CASE_EXCEPTION, {"id": found.exception_id}).one()._asdict()
        decisions = conn.execute(
            select(
                CaseDecision.id,
                CaseDecision.outcome,
                CaseDecision.payment_id,
                CaseDecision.reason,
                CaseDecision.decided_by,
                CaseDecision.decided_at,
                CaseApproval.id.label("approval_id"),
                CaseApproval.verdict,
                CaseApproval.reason.label("approval_reason"),
                CaseApproval.approved_by,
                CaseApproval.approved_at,
                CaseApproval.entry_id,
            )
            .outerjoin(CaseApproval, CaseApproval.decision_id == CaseDecision.id)
            .where(CaseDecision.case_id == case_id)
            .order_by(CaseDecision.id)
        ).all()
        others = (
            []
            if found.payment_id is None
            else list(
                conn.execute(OTHER_CASES, {"payment": found.payment_id, "id": case_id}).scalars()
            )
        )
    return found._asdict() | {
        "subject": subject,
        "decisions": [_decision(row) for row in decisions],
        "other_cases": others,
    }


def _decision(row: Any) -> dict[str, Any]:
    decision = {
        "id": row.id,
        "outcome": row.outcome,
        "payment_id": row.payment_id,
        "reason": row.reason,
        "decided_by": row.decided_by,
        "decided_at": row.decided_at,
    }
    approval = None
    if row.approval_id is not None:
        approval = {
            "id": row.approval_id,
            "verdict": row.verdict,
            "reason": row.approval_reason,
            "approved_by": row.approved_by,
            "approved_at": row.approved_at,
            "entry_id": row.entry_id,
        }
    return decision | {"approval": approval}


class DecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    outcome: Outcome
    payment_id: UUID | None = None  # the payment a MATCH_PAYMENT settles
    reason: Reason


class ApprovalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    verdict: Verdict
    reason: Reason


@router.post("/cases/{case_id}/decisions", status_code=201)
def decide(
    case_id: Annotated[int, Path(ge=1, le=_BIGINT_MAX)],
    body: DecisionRequest,
    idempotency_key: Annotated[Name, Header(alias="Idempotency-Key")],
    caller: CaseWriter,
    request: Request,
    response: Response,
) -> dict[str, Any]:
    """Label a case, or propose what to do about its money. A proposal waits for a
    client other than this one to approve it."""
    decision = cases.decide(
        request.app.state.engine,
        case_id=case_id,
        outcome=body.outcome,
        payment_id=body.payment_id,
        reason=body.reason,
        client_id=caller.client_id,
        idempotency_key=idempotency_key,
        actor=f"api-key:{caller.key_id}",
    )
    if decision.replayed:
        response.status_code = 200
    response.headers["Location"] = f"/v1/cases/{case_id}"
    log.info("case %s decided %s, replayed=%s", case_id, decision.outcome, decision.replayed)
    return {
        "id": decision.id,
        "case_id": decision.case_id,
        "outcome": decision.outcome,
        "payment_id": decision.payment_id,
        "needs_approval": decision.outcome in MOVES_MONEY,
    }


@router.post("/decisions/{decision_id}/approval", status_code=201)
def answer(
    decision_id: Annotated[int, Path(ge=1, le=_BIGINT_MAX)],
    body: ApprovalRequest,
    idempotency_key: Annotated[Name, Header(alias="Idempotency-Key")],
    caller: CaseWriter,
    request: Request,
    response: Response,
) -> dict[str, Any]:
    """Approve or reject a proposal. An approval moves the money at once."""
    approval = cases.answer(
        request.app.state.engine,
        decision_id=decision_id,
        verdict=body.verdict,
        reason=body.reason,
        client_id=caller.client_id,
        idempotency_key=idempotency_key,
        actor=f"api-key:{caller.key_id}",
    )
    if approval.replayed:
        response.status_code = 200
    log.info("decision %s %s, replayed=%s", decision_id, approval.verdict, approval.replayed)
    return {
        "id": approval.id,
        "decision_id": approval.decision_id,
        "verdict": approval.verdict,
        "entry_id": approval.entry_id,
    }
