"""Scrape job creation, status, and history endpoints (workspace-scoped)."""

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.deps import AuthContext, get_auth_context, require_role, require_workspace_access
from app.core.db import get_db
from app.models.job import ScrapeJobMetadata
from app.scraping.schemas import ScrapeJobSpec
from app.workers.scrape_tasks import run_scrape_job

router = APIRouter(tags=["scraping"])


class ScrapeRequest(BaseModel):
    workspace_id: uuid.UUID
    keyword: str = Field(min_length=1, max_length=200)
    lang: str = Field(default="en", min_length=2, max_length=5)
    max_depth: int = Field(default=1, ge=1, le=100)
    fast_mode: bool = False
    extract_email: bool = False
    lat: float | None = None
    lon: float | None = None
    zoom: int = Field(default=15, ge=1, le=21)
    radius_meters: float | None = Field(default=None, gt=0)
    grid_bbox: str | None = None
    grid_cell_km: float = Field(default=1.0, gt=0)


class ScrapeJobResponse(BaseModel):
    id: uuid.UUID
    workspace_id: uuid.UUID
    celery_task_id: str | None
    keyword: str
    status: str
    result_count: int


@router.post("/scrape", response_model=ScrapeJobResponse, status_code=status.HTTP_202_ACCEPTED)
def create_scrape_job(
    body: ScrapeRequest,
    auth: AuthContext = Depends(get_auth_context),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
) -> ScrapeJobResponse:
    member = require_workspace_access(body.workspace_id, auth, db)
    require_role(member, "member")

    job = ScrapeJobMetadata(
        workspace_id=body.workspace_id,
        api_key_id=auth.api_key_id,
        celery_task_id=None,
        keyword=body.keyword,
        status="queued",
        result_count=0,
    )
    db.add(job)
    db.commit()
    db.refresh(job)

    spec = ScrapeJobSpec(
        workspace_id=str(body.workspace_id),
        keyword=body.keyword,
        lang=body.lang,
        max_depth=body.max_depth,
        fast_mode=body.fast_mode,
        extract_email=body.extract_email,
        lat=body.lat,
        lon=body.lon,
        zoom=body.zoom,
        radius_meters=body.radius_meters,
        grid_bbox=body.grid_bbox,
        grid_cell_km=body.grid_cell_km,
    )
    async_result = run_scrape_job.delay(spec.model_dump(), job_metadata_id=str(job.id))
    task_id = str(async_result.id) if getattr(async_result, "id", None) else None
    if task_id is not None:
        job.celery_task_id = task_id
        db.commit()
        db.refresh(job)

    return ScrapeJobResponse(
        id=job.id,
        workspace_id=job.workspace_id,
        celery_task_id=job.celery_task_id,
        keyword=job.keyword,
        status=job.status,
        result_count=job.result_count,
    )


@router.get("/jobs", response_model=list[ScrapeJobResponse])
def list_jobs(
    workspace_id: uuid.UUID,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    auth: AuthContext = Depends(get_auth_context),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
) -> list[ScrapeJobResponse]:
    require_workspace_access(workspace_id, auth, db)
    rows = db.execute(
        select(ScrapeJobMetadata)
        .where(ScrapeJobMetadata.workspace_id == workspace_id)
        .order_by(ScrapeJobMetadata.created_at.desc())
        .limit(limit)
        .offset(offset)
    ).scalars()
    return [
        ScrapeJobResponse(
            id=j.id,
            workspace_id=j.workspace_id,
            celery_task_id=j.celery_task_id,
            keyword=j.keyword,
            status=j.status,
            result_count=j.result_count,
        )
        for j in rows
    ]


@router.get("/jobs/{job_id}", response_model=ScrapeJobResponse)
def get_job(
    job_id: uuid.UUID,
    workspace_id: uuid.UUID,
    auth: AuthContext = Depends(get_auth_context),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
) -> ScrapeJobResponse:
    require_workspace_access(workspace_id, auth, db)
    job = db.execute(
        select(ScrapeJobMetadata).where(
            ScrapeJobMetadata.id == job_id,
            ScrapeJobMetadata.workspace_id == workspace_id,
        )
    ).scalar_one_or_none()
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="job not found")
    return ScrapeJobResponse(
        id=job.id,
        workspace_id=job.workspace_id,
        celery_task_id=job.celery_task_id,
        keyword=job.keyword,
        status=job.status,
        result_count=job.result_count,
    )
