"""FastAPI application entrypoint for P0 foundation."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.api.v1 import api_v1_router
from app.core.config import Settings, get_settings
from app.core.db import get_db, reset_db_state
from app.core.logging import configure_logging, get_logger
from app.web import web_router


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build and configure the FastAPI application."""
    cfg = settings or get_settings()
    configure_logging(level=cfg.log_level, json_logs=cfg.log_json)
    logger = get_logger("app")

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        logger.info("application_starting", app_name=cfg.app_name, env=cfg.app_env)
        yield
        logger.info("application_stopping", app_name=cfg.app_name, env=cfg.app_env)
        reset_db_state()

    application = FastAPI(
        title=cfg.app_name,
        version="0.1.0",
        debug=cfg.app_debug,
        lifespan=lifespan,
    )

    @application.get("/health", tags=["health"])
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "service": cfg.app_name,
            "environment": cfg.app_env,
        }

    @application.get("/api/v1/health", tags=["health"])
    def api_v1_health() -> dict[str, Any]:
        return {
            "status": "ok",
            "service": cfg.app_name,
            "environment": cfg.app_env,
        }

    @application.get("/health/db", tags=["health"])
    def health_db(db: Session = Depends(get_db)) -> dict[str, Any]:  # noqa: B008
        db.execute(text("SELECT 1"))
        return {"status": "ok", "database": "reachable"}

    application.include_router(api_v1_router)
    application.include_router(web_router)

    return application


app = create_app()
