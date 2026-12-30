"""Celery scrape task wiring Google Maps scraper output to P2 IngestionService."""

import time
import uuid
from typing import Any

from sqlalchemy.orm import Session

from app.core.db import get_session_factory
from app.core.logging import get_logger
from app.ingestion.service import IngestionService
from app.models.job import ScrapeJobMetadata
from app.monitoring.events import emit_event
from app.scraping.grid import BoundingBox, generate_grid_cells
from app.scraping.jobs.email_extractor import fetch_website_emails
from app.scraping.jobs.place_browser import extract_place_from_page
from app.scraping.jobs.search_browser import discover_place_links
from app.scraping.jobs.search_fast import run_fast_search
from app.scraping.schemas import PlaceEntry, ScrapeJobSpec
from app.workers.celery_app import celery_app
from app.workers.pipeline import process_workspace_observations

logger = get_logger("app.workers.scrape_tasks")


def _get_or_create_job_metadata(
    session: Session,
    *,
    workspace_id: uuid.UUID,
    keyword: str,
    celery_task_id: str | None,
    job_metadata_id: uuid.UUID | None = None,
) -> ScrapeJobMetadata:
    if job_metadata_id is not None:
        existing = session.get(ScrapeJobMetadata, job_metadata_id)
        if existing is None:
            raise ValueError(f"ScrapeJobMetadata {job_metadata_id} not found")
        if existing.workspace_id != workspace_id:
            raise ValueError("ScrapeJobMetadata belongs to a different workspace")
        existing.status = "running"
        if celery_task_id and not existing.celery_task_id:
            existing.celery_task_id = celery_task_id
        session.commit()
        session.refresh(existing)
        return existing

    job = ScrapeJobMetadata(
        workspace_id=workspace_id,
        celery_task_id=celery_task_id,
        keyword=keyword,
        status="running",
        result_count=0,
    )
    session.add(job)
    session.commit()
    session.refresh(job)
    return job


def execute_scrape_job(
    spec: ScrapeJobSpec,
    *,
    session: Session,
    celery_task_id: str | None = None,
    job_metadata_id: str | None = None,
    source_job_id: str | None = None,
    finalize_job_row: bool = True,
    defer_pipeline: bool = False,
) -> dict[str, Any]:
    """Run a scrape job and persist raw observations via P2 IngestionService.

    The three trailing parameters exist for the P12 bulk path and default to today's
    behaviour, so single-keyword jobs are completely unchanged:

    * ``source_job_id`` — provenance tag written onto raw observations (the bulk path
      tags them with the child job id so a parent's business count can be computed).
    * ``finalize_job_row`` — when False the caller owns the job row's terminal state
      (bulk children need an owner-guarded transition that also bumps parent counters).
    * ``defer_pipeline`` — when True the P4->P6->P7 pipeline is not run per job; the
      bulk parent runs it once after all children reach a terminal state.
    """
    workspace_id = uuid.UUID(spec.workspace_id)
    meta_uuid = uuid.UUID(job_metadata_id) if job_metadata_id else None
    job_meta = _get_or_create_job_metadata(
        session,
        workspace_id=workspace_id,
        keyword=spec.keyword,
        celery_task_id=celery_task_id,
        job_metadata_id=meta_uuid,
    )

    _emit(
        "task_received",
        workspace_id=workspace_id,
        job_id=job_meta.id,
        parent_job_id=job_meta.parent_id,
        message=f"worker started query {spec.keyword!r}",
        data={"celery_task_id": celery_task_id, "fast_mode": spec.fast_mode},
        dedupe_key=celery_task_id or str(job_meta.id),
    )
    _emit(
        "request_started",
        workspace_id=workspace_id,
        job_id=job_meta.id,
        parent_job_id=job_meta.parent_id,
        message="google maps request started",
        data={
            "mode": "fast" if spec.fast_mode else "browser",
            "grid_cells": 1 if not spec.grid_bbox else 0,
            "keyword": spec.keyword,
        },
        dedupe_key=celery_task_id or str(job_meta.id),
    )
    request_started = time.perf_counter()
    try:
        entries = _collect_entries(spec)
        _emit(
            "request_completed",
            workspace_id=workspace_id,
            job_id=job_meta.id,
            parent_job_id=job_meta.parent_id,
            message=f"parsed {len(entries)} businesses",
            data={
                "entries": len(entries),
                "duration_ms": int((time.perf_counter() - request_started) * 1000),
            },
            dedupe_key=celery_task_id or str(job_meta.id),
        )
        if spec.extract_email:
            for entry in entries:
                if entry.web_site and not entry.emails:
                    entry.emails = fetch_website_emails(entry.web_site)

        ingestion = IngestionService(session)
        batch = ingestion.ingest_batch(
            workspace_id=workspace_id,
            payloads=[entry.to_raw_payload() for entry in entries],
            source="google_maps",
            source_job_id=source_job_id or celery_task_id or str(job_meta.id),
            search_query=spec.keyword,
            scrape_job_metadata_id=job_meta.id,
        )

        observed = batch.inserted + batch.duplicate
        _emit(
            "observations_saved",
            workspace_id=workspace_id,
            job_id=job_meta.id,
            parent_job_id=job_meta.parent_id,
            message=f"raw observations: {batch.inserted} new, {batch.duplicate} duplicate",
            data={
                "inserted": batch.inserted,
                "duplicate": batch.duplicate,
                "failed": batch.failed,
            },
            dedupe_key=celery_task_id or str(job_meta.id),
        )
        _emit(
            "businesses_collected",
            workspace_id=workspace_id,
            job_id=job_meta.id,
            parent_job_id=job_meta.parent_id,
            message=f"{observed} businesses collected",
            data={"observed": observed, "keyword": spec.keyword},
            dedupe_key=celery_task_id or str(job_meta.id),
        )
        if finalize_job_row:
            job_meta.status = "completed"
            job_meta.result_count = observed
            session.commit()

        counters: dict[str, int] = {}
        if not defer_pipeline:
            # Connect P4 (normalization/dedup) -> P6 (classification) -> P7 (scoring).
            pipeline_counters = process_workspace_observations(
                session,
                workspace_id=workspace_id,
                limit=max(200, observed),
            )
            counters = pipeline_counters.to_dict()

        if finalize_job_row:
            _emit(
                "job_completed",
                workspace_id=workspace_id,
                job_id=job_meta.id,
                parent_job_id=job_meta.parent_id,
                message=f"job completed with {observed} businesses",
                data={"result_count": observed, "counters": counters},
                dedupe_key=celery_task_id or str(job_meta.id),
            )
        logger.info(
            "scrape_job_completed",
            workspace_id=str(workspace_id),
            job_metadata_id=str(job_meta.id),
            inserted=batch.inserted,
            duplicate=batch.duplicate,
            failed=batch.failed,
            **counters,
        )
        return {
            "job_metadata_id": str(job_meta.id),
            "workspace_id": str(workspace_id),
            "status": job_meta.status,
            "result_count": job_meta.result_count,
            # ``observed`` is the authoritative per-job count even when the caller
            # (bulk path) owns finalizing the job row.
            "observed": observed,
            "inserted": batch.inserted,
            "duplicate": batch.duplicate,
            "failed": batch.failed,
            **counters,
        }
    except Exception as exc:
        session.rollback()
        if finalize_job_row:
            failed_job = session.get(ScrapeJobMetadata, job_meta.id) or job_meta
            failed_job.status = "failed"
            session.add(failed_job)
            session.commit()
        _emit(
            "job_failed" if finalize_job_row else "query_failed",
            workspace_id=workspace_id,
            job_id=job_meta.id,
            parent_job_id=job_meta.parent_id,
            message=f"query failed: {str(exc)[:300]}",
            data={"error": str(exc)[:500], "error_type": type(exc).__name__},
            level="error",
            dedupe_key=f"{celery_task_id or job_meta.id}:failed",
        )
        logger.error(
            "scrape_job_failed",
            workspace_id=str(workspace_id),
            job_metadata_id=str(job_meta.id),
            error=str(exc),
        )
        raise


def _emit(
    event_type: str,
    *,
    workspace_id: object,
    job_id: object = None,
    parent_job_id: object = None,
    message: str = "",
    data: dict[str, object] | None = None,
    level: str = "info",
    dedupe_key: str | None = None,
) -> None:
    """Best-effort monitoring event; a failure here must never affect the scrape."""
    try:
        emit_event(
            workspace_id=workspace_id,
            event_type=event_type,
            job_id=job_id,
            parent_job_id=parent_job_id,
            message=message,
            data=data or {},
            level=level,
            dedupe_key=dedupe_key,
        )
    except Exception as exc:  # noqa: BLE001 - monitoring is never allowed to break a scrape
        logger.warning("monitoring_emit_suppressed", event_type=event_type, error=str(exc)[:200])


def _collect_entries(spec: ScrapeJobSpec) -> list[PlaceEntry]:
    if spec.grid_bbox:
        bbox = BoundingBox.parse(spec.grid_bbox)
        cells = generate_grid_cells(bbox, spec.grid_cell_km)
        results: list[PlaceEntry] = []
        for cell in cells:
            results.extend(run_fast_search(spec, lat=cell.lat, lon=cell.lon))
        return results

    if spec.fast_mode:
        return run_fast_search(spec)

    links = discover_place_links(spec)
    entries: list[PlaceEntry] = []
    for link in links:
        entry = extract_place_from_page(
            link,
            search_query=spec.keyword,
            timeout_seconds=spec.timeout_seconds,
        )
        if entry is not None:
            entries.append(entry)
    return entries


@celery_app.task(bind=True, name="app.workers.scrape_tasks.run_scrape_job")
def run_scrape_job(
    self: Any,
    spec_dict: dict[str, Any],
    job_metadata_id: str | None = None,
) -> dict[str, Any]:
    """Celery entrypoint for running a Google Maps scrape job."""
    spec = ScrapeJobSpec.model_validate(spec_dict)
    session = get_session_factory()()
    try:
        task_id = getattr(self.request, "id", None)
        return execute_scrape_job(
            spec,
            session=session,
            celery_task_id=task_id,
            job_metadata_id=job_metadata_id,
        )
    finally:
        session.close()
