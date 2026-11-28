"""HTTP application. M0 exposes liveness and readiness only."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Response, status
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from veriledger.config import Settings, load_settings
from veriledger.db import make_engine

log = logging.getLogger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the app. Run with: uvicorn veriledger.app:create_app --factory"""
    settings = settings or load_settings()
    engine = make_engine(settings.database_url)  # lazy: connects on first use, not here

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        engine.dispose()

    app = FastAPI(title="VeriLedger", lifespan=lifespan)

    @app.get("/health")
    def health() -> dict[str, str]:
        # Liveness only: deliberately checks no dependencies.
        return {"status": "ok"}

    @app.get("/ready")
    def ready(response: Response) -> dict[str, str]:
        try:
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
        except SQLAlchemyError:
            log.exception("readiness check failed: database unavailable")
            response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
            return {"status": "unavailable"}
        return {"status": "ok"}

    return app
