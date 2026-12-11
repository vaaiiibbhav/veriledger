"""Helpers for tests that call the HTTP API."""

from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import Engine

from veriledger import ops

BOTH_SCOPES = ("read", "transactions:write")


def bearer(
    admin_engine: Engine, client_id: str | None = None, scopes: tuple[str, ...] = BOTH_SCOPES
) -> dict[str, str]:
    """Headers carrying a new key, for a new client unless one is named."""
    token = ops.create_key(
        admin_engine, client_id=client_id or f"client-{uuid4()}", scopes=list(scopes)
    )
    return {"Authorization": f"Bearer {token}"}


def payload(accounts: tuple[UUID, UUID], **changes: object) -> dict[str, Any]:
    return {
        "external_ref": f"ref-{uuid4()}",
        "kind": "PAYMENT",
        "debit_account_id": str(accounts[0]),
        "credit_account_id": str(accounts[1]),
        "amount_minor": 40,
        "currency": "INR",
        "description": "order 12",
    } | changes
