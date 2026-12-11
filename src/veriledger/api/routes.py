"""The /v1 routes. Request bodies are untrusted: strict types, bounded strings, and no
unknown fields."""

import logging
from collections.abc import Callable
from typing import Annotated, Any, Self
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import Engine, select

from veriledger.api.auth import Caller, authenticate
from veriledger.api.problems import ProblemError
from veriledger.audit import AuditLog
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
