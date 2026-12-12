"""Runtime configuration. Read from environment variables only; never from files in the repo."""

import os
from dataclasses import dataclass, field

from sqlalchemy import URL, make_url
from sqlalchemy.exc import ArgumentError


class ConfigError(RuntimeError):
    """A required environment variable is missing, blank or malformed."""


def require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ConfigError(f"environment variable {name} is required")
    return value


def require_database_url(name: str) -> URL:
    try:
        return make_url(require_env(name))
    except ArgumentError:
        # Never echo the value: it would contain the password.
        raise ConfigError(f"environment variable {name} is not a valid database URL") from None


@dataclass(frozen=True)
class Settings:
    # A SQLAlchemy URL masks its password in repr() and str().
    database_url: URL
    redis_url: str = field(repr=False)  # a plain string, which may carry a password
    # The client whose payments the public demo page shows. Unset: no demo page.
    demo_client_id: str | None = None


def load_settings() -> Settings:
    return Settings(
        database_url=require_database_url("VERILEDGER_DATABASE_URL"),
        redis_url=require_env("VERILEDGER_REDIS_URL"),
        demo_client_id=os.environ.get("VERILEDGER_DEMO_CLIENT_ID", "").strip() or None,
    )
