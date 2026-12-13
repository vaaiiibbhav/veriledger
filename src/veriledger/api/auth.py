"""API keys (ADR-0005): `Authorization: Bearer vl_<key id>_<secret>`. Only the secret's
SHA-256 is stored."""

import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass

from sqlalchemy import Engine, select

from veriledger.api.models import ApiKey

SCOPES = ("read", "transactions:write", "cases:read", "cases:write")
_TOKEN = re.compile(r"vl_([0-9a-f]{16})_([0-9a-f]{64})")
_NO_SUCH_KEY = "0" * 64  # compared when the key id is unknown


@dataclass(frozen=True)
class NewKey:
    key_id: str
    token: str  # shown once, never stored
    secret_hash: str


@dataclass(frozen=True)
class Caller:
    key_id: str
    client_id: str
    scopes: frozenset[str]


def hash_secret(secret: str) -> str:
    # A fast hash is enough: the secret is 256 random bits, so there is nothing to guess.
    return hashlib.sha256(secret.encode()).hexdigest()


def new_key() -> NewKey:
    key_id, secret = secrets.token_hex(8), secrets.token_hex(32)
    return NewKey(key_id, f"vl_{key_id}_{secret}", hash_secret(secret))


def authenticate(engine: Engine, token: str) -> Caller | None:
    """The caller a token belongs to, or None. Revocation is read on every request."""
    match = _TOKEN.fullmatch(token)
    if match is None:
        return None
    key_id, secret = match.groups()
    with engine.connect() as conn:
        key = conn.execute(
            select(ApiKey.client_id, ApiKey.secret_hash, ApiKey.scopes, ApiKey.revoked_at).where(
                ApiKey.id == key_id
            )
        ).first()
    stored = _NO_SUCH_KEY if key is None else key.secret_hash
    matches = hmac.compare_digest(hash_secret(secret), stored)
    if key is None or not matches or key.revoked_at is not None:
        return None
    return Caller(key_id, key.client_id, frozenset(key.scopes))
