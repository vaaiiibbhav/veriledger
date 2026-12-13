"""RFC 9457 problem details, and the request body limit.

Error bodies never carry driver or stack-trace text. That goes to the log, under the
same trace id.
"""

import logging
from http import HTTPStatus
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from veriledger.ledger import errors

log = logging.getLogger(__name__)

MAX_BODY = 16 * 1024
_MAX_ERRORS = 20
_STATUS_OF_RULE: dict[str, int] = {
    errors.IdempotencyConflictError.code: 409,
    errors.DuplicateExternalRefError.code: 409,
    errors.AccountCurrencyMismatchError.code: 422,
    errors.AccountNotFoundError.code: 404,
    errors.CaseNotFoundError.code: 404,
    errors.DecisionNotFoundError.code: 404,
    errors.OutcomeNotAllowedError.code: 422,
    errors.NotAProposalError.code: 422,
    errors.CaseDecidedError.code: 409,
    errors.ProposalPendingError.code: 409,
    errors.ProposalAnsweredError.code: 409,
    errors.PaymentNotOpenError.code: 409,
    errors.NoDifferenceAccountError.code: 409,
    errors.SecondPersonRequiredError.code: 403,
}


class ProblemError(Exception):
    def __init__(
        self, status: int, code: str, detail: str, headers: dict[str, str] | None = None
    ) -> None:
        super().__init__(detail)
        self.status, self.code, self.detail, self.headers = status, code, detail, headers


def problem_response(
    status: int,
    code: str,
    detail: str,
    *,
    invalid: list[dict[str, object]] | None = None,
    headers: dict[str, str] | None = None,
    trace_id: str | None = None,
) -> JSONResponse:
    body: dict[str, object] = {
        "type": "about:blank",
        "title": HTTPStatus(status).phrase,
        "status": status,
        "code": code,
        "detail": detail,
        "trace_id": trace_id or uuid4().hex,
    }
    if invalid is not None:
        body["errors"] = invalid
    return JSONResponse(
        body, status_code=status, headers=headers, media_type="application/problem+json"
    )


def _bounded(part: object) -> str:
    """A location or message can quote a field name the client invented."""
    return str(part)[:100]


def _unexpected(status: int, code: str, detail: str, error: Exception) -> JSONResponse:
    trace_id = uuid4().hex
    log.error("trace_id=%s %s", trace_id, code, exc_info=error)
    return problem_response(status, code, detail, trace_id=trace_id)


def _internal(error: Exception) -> JSONResponse:
    return _unexpected(500, "INTERNAL_ERROR", "the request could not be completed", error)


def _unavailable(error: Exception) -> JSONResponse:
    return _unexpected(503, "DEPENDENCY_UNAVAILABLE", "try again later", error)


def install(app: FastAPI) -> None:
    """Answer every failure with a problem document."""

    @app.exception_handler(ProblemError)
    def problem(_: Request, error: ProblemError) -> JSONResponse:
        return problem_response(error.status, error.code, error.detail, headers=error.headers)

    @app.exception_handler(RequestValidationError)
    def invalid_request(_: Request, error: RequestValidationError) -> JSONResponse:
        # The location and the rule, not the value that broke it (a parser's message
        # may quote the one character it stopped at). Besides leaking the value,
        # echoing a lone surrogate would make the error response itself fail.
        invalid: list[dict[str, object]] = [
            {
                "location": [_bounded(part) for part in item["loc"]],
                "message": _bounded(item["msg"]),
                "type": item["type"],
            }
            for item in error.errors()[:_MAX_ERRORS]
        ]
        return problem_response(422, "INVALID_REQUEST", "the request is not valid", invalid=invalid)

    @app.exception_handler(HTTPException)
    def http_error(_: Request, error: HTTPException) -> JSONResponse:
        codes = {404: "NOT_FOUND", 405: "METHOD_NOT_ALLOWED"}
        code = codes.get(error.status_code, "HTTP_ERROR")
        headers = None if error.headers is None else dict(error.headers)
        return problem_response(error.status_code, code, str(error.detail), headers=headers)

    @app.exception_handler(errors.LedgerError)
    def rule(_: Request, error: errors.LedgerError) -> JSONResponse:
        status = _STATUS_OF_RULE.get(error.code)
        if status is None:  # a rule that no valid request should be able to reach
            return _internal(error)
        return problem_response(status, error.code, error.message)

    app.exception_handler(OperationalError)(lambda _, error: _unavailable(error))
    app.exception_handler(PoolTimeoutError)(lambda _, error: _unavailable(error))
    app.exception_handler(Exception)(lambda _, error: _internal(error))


class BodyLimit:
    """Refuses a body over the limit before the app sees any of it. It counts bytes as
    they arrive, so a chunked body without a Content-Length is held to it too."""

    def __init__(self, app: ASGIApp, limit: int = MAX_BODY) -> None:
        self.app, self.limit = app, limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        body = bytearray()
        more = True
        while more:
            message = await receive()
            if message["type"] != "http.request":
                return  # the client went away
            body += message.get("body", b"")
            if len(body) > self.limit:
                too_large = problem_response(
                    413, "BODY_TOO_LARGE", f"the body is larger than {self.limit} bytes"
                )
                await too_large(scope, receive, send)
                return
            more = message.get("more_body", False)
        unread: list[Message] = [{"type": "http.request", "body": bytes(body), "more_body": False}]

        async def replay() -> Message:
            return unread.pop() if unread else await receive()

        await self.app(scope, replay, send)
