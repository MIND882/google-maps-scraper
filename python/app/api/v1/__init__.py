"""Versioned REST API v1 routers."""

from fastapi import APIRouter

from app.api.v1.auth import router as auth_router
from app.api.v1.leads import router as leads_router
from app.api.v1.monitor import router as monitor_router
from app.api.v1.scrape import router as scrape_router
from app.api.v1.workspaces import router as workspaces_router

api_v1_router = APIRouter(prefix="/api/v1")
api_v1_router.include_router(auth_router)
api_v1_router.include_router(workspaces_router)
api_v1_router.include_router(scrape_router)
api_v1_router.include_router(leads_router)
api_v1_router.include_router(monitor_router)

__all__ = ["api_v1_router"]
