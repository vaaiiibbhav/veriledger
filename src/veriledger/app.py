"""HTTP application: the /v1 API, plus liveness, readiness and metrics."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Response, status
from fastapi.responses import PlainTextResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from veriledger.api import metrics, problems, routes
from veriledger.config import Settings, load_settings
from veriledger.db import make_engine
from veriledger.demo import routes as demo
from veriledger.events import streams

log = logging.getLogger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the app. Run with: uvicorn veriledger.app:create_app --factory"""
    settings = settings or load_settings()
    engine = make_engine(settings.database_url)  # lazy: connects on first use, not here
    redis = streams.connect(settings.redis_url)  # lazy too, and only /metrics uses it

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        engine.dispose()
        redis.close()

    app = FastAPI(title="VeriLedger", lifespan=lifespan)
    app.state.engine = engine
    app.add_middleware(problems.BodyLimit)
    problems.install(app)
    app.include_router(routes.router)
    if settings.demo_client_id:
        app.include_router(demo.router(engine, settings.demo_client_id))

    # No key for these three: they carry no ledger data, and the server binds to
    # 127.0.0.1.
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

    @app.get("/metrics", response_class=PlainTextResponse)
    def prometheus_metrics() -> PlainTextResponse:
        return PlainTextResponse(
            metrics.render(engine, redis), media_type="text/plain; version=0.0.4"
        )

    return app
