from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import URL, text

from veriledger.db import make_engine

ALEMBIC_INI = Path(__file__).resolve().parents[2] / "alembic.ini"


def current_revisions(url: URL) -> list[str]:
    engine = make_engine(url)
    try:
        with engine.connect() as conn:
            return list(conn.execute(text("SELECT version_num FROM alembic_version")).scalars())
    finally:
        engine.dispose()


def test_migrations_round_trip_and_match_models(
    monkeypatch: pytest.MonkeyPatch, admin_test_url: URL
) -> None:
    monkeypatch.setenv(
        "VERILEDGER_MIGRATIONS_DATABASE_URL", admin_test_url.render_as_string(hide_password=False)
    )
    cfg = Config(str(ALEMBIC_INI))

    command.upgrade(cfg, "head")
    assert current_revisions(admin_test_url) == ["0001"]
    command.check(cfg)  # raises if the models and the migrations disagree

    command.downgrade(cfg, "base")
    assert current_revisions(admin_test_url) == []

    command.upgrade(cfg, "head")
    assert current_revisions(admin_test_url) == ["0001"]
