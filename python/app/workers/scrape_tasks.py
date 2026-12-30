"""Celery scrape task wiring Google Maps scraper output to P2 IngestionService.

P15 added an engine choice in front of ingestion: the repository's Go implementation can run
as a subprocess (``app.scraping.goengine``) and stream its businesses in as they are scraped.
The Python ports stay exactly as they were and remain the default whenever the Go binary is not
installed, so this module's contract — one job row, raw observations, P4→P6→P7 — is unchanged.
"""

import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.db import get_session_factory
from app.core.logging import get_logger
from app.ingestion.service import IngestionService
from app.ingestion.writer import BatchIngestionResult
from app.models.job import ScrapeJobMetadata
from app.models.monitoring import (
    EVENT_BUSINESSES_COLLECTED,
    EVENT_ENGINE_REPORTED,
    EVENT_OBSERVATIONS_SAVED,
    EVENT_REQUEST_COMPLETED,
    EVENT_REQUEST_STARTED,
)
from app.monitoring.events import emit_event
from app.scraping.goengine.binary import probe as probe_go_engine
from app.scraping.goengine.binary import resolve_engine
from app.scraping.goengine.errors import (
    GoEngineAttention,
    GoEngineCancelled,
    GoEngineError,
    GoEngineRateLimited,
)
from app.scraping.goengine.runner import GoRunStats, run_go_scrape
from app.scraping.grid import BoundingBox, generate_grid_cells
from app.scraping.jobs.email_extractor import fetch_website_emails
from app.scraping.jobs.place_browser import extract_place_from_page
from app.scraping.jobs.search_browser import discover_place_links
from app.scraping.jobs.search_fast import run_fast_search
from app.scraping.schemas import PlaceEntry, ScrapeJobSpec
from app.workers.celery_app import celery_app
from app.workers.pipeline import process_workspace_observations

logger = get_logger("app.workers.scrape_tasks")

CANCELLATION_POLL_SECONDS = 15.0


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


@dataclass(slots=True)
class CollectedRun:
    """What an engine call produced, and which engine produced it."""

    entries: list[PlaceEntry] = field(default_factory=list)
    engine: str = "python"
    stats: dict[str, Any] = field(default_factory=dict)


class _IngestionStream:
    """Persist engine results through P2 as they arrive, accumulating the batch totals.

    The Go engine hands over batches while it is still running, so a job that is cancelled,
    throttled or killed mid-run has already written everything it collected: the durable record
    never depends on the subprocess surviving to the end. ``finalize`` then ingests whatever a
    callback-driven run did not already persist (for the Python engine, that is everything).

    Ingestion errors propagate — they are real scrape failures. Emission errors never do, because
    monitoring must not introduce a failure mode into scraping.
    """

    def __init__(
        self,
        session: Session,
        *,
        workspace_id: uuid.UUID,
        job_meta: ScrapeJobMetadata,
        source_job_id: str,
        keyword: str,
        emit: Callable[..., None],
        dedupe_prefix: str,
    ) -> None:
        self.session = session
        self.workspace_id = workspace_id
        self.job_meta = job_meta
        self.source_job_id = source_job_id
        self.keyword = keyword
        self._emit = emit
        self._dedupe_prefix = dedupe_prefix
        self._ingestion = IngestionService(session)
        self._seen: set[int] = set()
        self._batches = 0
        self.inserted = 0
        self.duplicate = 0
        self.failed = 0

    @property
    def ingested_any(self) -> bool:
        return self._batches > 0

    def ingest(self, entries: list[PlaceEntry]) -> None:
        """Write one streamed batch of businesses."""
        fresh = [entry for entry in entries if id(entry) not in self._seen]
        if not fresh:
            return
        self._batches += 1
        result = self._ingestion.ingest_batch(
            workspace_id=self.workspace_id,
            payloads=[entry.to_raw_payload() for entry in fresh],
            source="google_maps",
            source_job_id=self.source_job_id or str(self.job_meta.id),
            search_query=self.keyword,
            scrape_job_metadata_id=self.job_meta.id,
        )
        self._seen.update(id(entry) for entry in entries)
        self.inserted += result.inserted
        self.duplicate += result.duplicate
        self.failed += result.failed
        observed = result.inserted + result.duplicate
        if not observed and not result.failed:
            return
        dedupe = f"{self._dedupe_prefix}:b{self._batches}" if self._dedupe_prefix else None
        self._emit(
            EVENT_OBSERVATIONS_SAVED,
            message=f"streamed {len(fresh)} businesses ({result.inserted} new)",
            data={
                "inserted": result.inserted,
                "duplicate": result.duplicate,
                "failed": result.failed,
                "batch": self._batches,
            },
            dedupe_key=dedupe,
        )
        self._emit(
            EVENT_BUSINESSES_COLLECTED,
            message=f"{self.inserted + self.duplicate} businesses collected",
            data={
                "observed": self.inserted + self.duplicate,
                "keyword": self.keyword,
                "engine": "go",
            },
            dedupe_key=dedupe,
        )

    def finalize(self, entries: list[PlaceEntry]) -> BatchIngestionResult:
        """Ingest anything not already streamed and hand back the authoritative totals."""
        remaining = [entry for entry in entries if id(entry) not in self._seen]
        if remaining:
            self.ingest(remaining)
        summary = BatchIngestionResult(
            inserted=self.inserted,
            duplicate=self.duplicate,
            failed=self.failed,
        )
        return summary


@dataclass(slots=True)
class _CancellationPoller:
    """Callable cancellation check that hits the database at most once per ``interval``.

    State lives on the instance rather than on a closure's function attributes: it is typed, and
    a scrape must be able to poll cancellation without a stray ``type: ignore`` trail.
    """

    job_id: uuid.UUID
    interval: float
    _at: float = 0.0
    _cached: bool = False
    _warned: bool = False

    def __call__(self) -> bool:
        now = time.monotonic()
        if now - self._at < self.interval:
            return self._cached
        self._at = now
        try:
            with get_session_factory()() as session:
                row = session.get(ScrapeJobMetadata, self.job_id)
                self._cached = bool(row is not None and row.status == "cancelled")
        except Exception as exc:  # noqa: BLE001 - a failed poll must never stop a scrape
            if not self._warned:
                # Once is enough: the same unreachable database would otherwise log per tick.
                self._warned = True
                logger.warning("cancellation_poll_failed", error=str(exc)[:200])
        return self._cached


def _cancellation_checker(
    job_meta: ScrapeJobMetadata, *, interval: float | None = None
) -> Callable[[], bool]:
    """Poll the child row so an in-flight Go run reacts to ``POST /bulk/{id}/cancel``.

    The engine is a subprocess, so cancellation is only real if something kills it; Celery's
    cooperative revoke cannot do that mid-scrape. The row is the source of truth (bulk
    finalization flips it to ``cancelled``), and the lookup is rate-limited because it runs
    alongside the results tail.
    """
    return _CancellationPoller(
        job_id=job_meta.id, interval=float(interval or CANCELLATION_POLL_SECONDS)
    )


def _log_engine_record(name: str, data: dict[str, Any]) -> None:
    """Surface the engine's own diagnosis in the application log.

    The durable event stream carries counts and outcomes; this carries *why* Google refused, so
    an operator tailing logs sees the throttle reason next to the job that hit it. Nothing here
    is parsed for data — a Go log rewording can only reduce log detail, never break ingestion.
    """
    if name != "engine_log":
        return
    fields = {key: str(value)[:200] for key, value in data.items()}
    if data.get("kind"):
        # A recognised refusal (429/503, sorry page, consent wall) is a warning about Google, not
        # about our code, and it is the one line worth keeping in a quiet log.
        logger.warning("go_engine_reported", **fields)
    else:
        logger.debug("go_engine_log", **fields)


def _engine_started_event(
    emit: Callable[..., None],
    *,
    spec: ScrapeJobSpec,
    engine: str,
    mode: str,
    version: str,
    dedupe_key: str | None,
    argv_text: str = "",
) -> None:
    emit(
        EVENT_REQUEST_STARTED,
        message=f"google maps request started via {engine} engine ({mode})",
        data={
            "mode": mode,
            "engine": engine,
            "engine_version": version,
            "grid_cells": 1 if not spec.grid_bbox else 0,
            "keyword": spec.keyword,
            "argv": argv_text[:300],
        },
        dedupe_key=dedupe_key,
    )


def collect_businesses(
    spec: ScrapeJobSpec,
    *,
    job_meta: ScrapeJobMetadata,
    stream: _IngestionStream,
    emit: Callable[..., None],
    dedupe_key: str | None,
) -> CollectedRun:
    """Collect one job's businesses with the configured engine.

    Selection lives here rather than in ``_collect_entries`` so the Python ports keep their
    original, separately tested behaviour. Order of preference: the Go engine when
    ``SCRAPE_ENGINE`` is ``go`` (or ``auto`` and the binary is installed), otherwise Python.

    A rate limit or an explicit cancellation is never retried through the other engine — running
    the same query again against a throttled egress IP is rate-limit avoidance, which the
    platform explicitly does not do.
    """
    settings = get_settings()
    engine = resolve_engine(settings)

    if engine == "go":
        probed = probe_go_engine(settings)
        _engine_started_event(
            emit,
            spec=spec,
            engine="go",
            mode=_engine_mode(spec),
            version=probed.version,
            dedupe_key=dedupe_key,
        )
        started = time.perf_counter()
        try:
            result = run_go_scrape(
                spec,
                job_id=str(job_meta.id),
                settings=settings,
                on_batch=stream.ingest,
                on_event=_log_engine_record,
                should_cancel=_cancellation_checker(
                    job_meta, interval=settings.go_engine_cancel_poll_seconds
                ),
            )
        except GoEngineCancelled as exc:
            _emit_engine_report(emit, exc.stats, started, "cancelled")
            raise
        except (GoEngineRateLimited, GoEngineAttention) as exc:
            # Google refused to answer. Re-running the same query through the Python port
            # would be a second attempt against the same condition, which the platform
            # treats as rate-limit avoidance, so the collected records stand and we stop.
            _emit_engine_report(emit, exc.stats, started, exc.cause)
            raise
        except GoEngineError as exc:
            can_fallback = bool(settings.go_engine_fallback_to_python)
            _emit_engine_report(
                emit,
                exc.stats,
                started,
                exc.cause,
                fallback=can_fallback,
                dedupe_prefix=dedupe_key,
            )
            if not can_fallback:
                raise
            logger.warning(
                "go_engine_fallback",
                job_metadata_id=str(job_meta.id),
                cause=exc.cause,
                error=str(exc)[:200],
            )
        else:
            _emit_engine_report(emit, result.stats, started, result.stats.status)
            return CollectedRun(
                entries=result.entries, engine="go", stats=result.stats.to_dict()
            )

    # Only probed in "auto" mode, where the answer explains *why* Python was chosen.
    auto_probe = probe_go_engine(settings) if settings.scrape_engine == "auto" else None
    _engine_started_event(
        emit,
        spec=spec,
        engine="python",
        mode=_engine_mode(spec),
        version=auto_probe.version if auto_probe else "",
        dedupe_key=dedupe_key,
    )
    return CollectedRun(entries=_collect_entries(spec), engine="python")


def _engine_mode(spec: ScrapeJobSpec) -> str:
    if spec.grid_bbox:
        return "grid"
    return "fast" if spec.fast_mode else "browser"


def _emit_engine_report(
    emit: Callable[..., None],
    stats: GoRunStats | None,
    started: float,
    status: str,
    *,
    fallback: bool = False,
    dedupe_prefix: str | None = None,
) -> None:
    """One durable event per engine run: what ran, how long, and why it stopped."""
    data: dict[str, Any] = {"engine": "go", "status": status}
    if stats is not None:
        data.update(stats.to_dict())
    # The reported outcome is authoritative even when the engine's own status field was set
    # before the driver decided what the run means (e.g. a cancelled timeout).
    data["status"] = status
    data["wall_ms"] = int((time.perf_counter() - started) * 1000)
    if fallback:
        data["fallback"] = True
    if fallback:
        # The run failed but the job did not: worth a warning, not an error.
        level = "warn"
    elif status in {"rate_limited", "blocked", "engine_crashed", "engine_missing"}:
        level = "error"
    elif status in {"consent", "timeout", "cancelled", "empty", "engine_error"}:
        level = "warn"
    else:
        level = "info"
    emit(
        EVENT_ENGINE_REPORTED,
        message=(
            f"go engine {status}: {data.get('entries', 0)} businesses in {data['wall_ms']}ms"
            + (" (falling back to python)" if fallback else "")
        ),
        data=data,
        level=level,
        dedupe_key=f"{dedupe_prefix}:fallback" if fallback and dedupe_prefix else None,
    )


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
    request_started = time.perf_counter()

    def emit(
        event_type: str,
        *,
        message: str = "",
        data: dict[str, Any] | None = None,
        level: str = "info",
        dedupe_key: str | None = None,
    ) -> None:
        _emit(
            event_type,
            workspace_id=workspace_id,
            job_id=job_meta.id,
            parent_job_id=job_meta.parent_id,
            message=message,
            data=data or {},
            level=level,
            dedupe_key=dedupe_key,
        )

    stream = _IngestionStream(
        session,
        workspace_id=workspace_id,
        job_meta=job_meta,
        source_job_id=source_job_id or celery_task_id or "",
        keyword=spec.keyword,
        emit=emit,
        dedupe_prefix=celery_task_id or str(job_meta.id),
    )
    collected_engine = resolve_engine(get_settings())
    try:
        collected = collect_businesses(
            spec,
            job_meta=job_meta,
            stream=stream,
            emit=emit,
            dedupe_key=celery_task_id or str(job_meta.id),
        )
        collected_engine = collected.engine
        entries = collected.entries
        emit(
            EVENT_REQUEST_COMPLETED,
            message=f"parsed {len(entries)} businesses via {collected.engine}",
            data={
                "entries": len(entries),
                "engine": collected.engine,
                "engine_stats": collected.stats,
                "duration_ms": int((time.perf_counter() - request_started) * 1000),
            },
            dedupe_key=celery_task_id or str(job_meta.id),
        )
        # The Go engine extracts emails itself (-email -> gmaps.EmailExtractJob), so the Python
        # crawler must not repeat every website fetch a second time.
        if spec.extract_email and collected.engine == "python":
            for entry in entries:
                if entry.web_site and not entry.emails:
                    entry.emails = fetch_website_emails(entry.web_site)

        batch = stream.finalize(entries)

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
            "engine": collected.engine,
            "engine_stats": collected.stats,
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
        # Records streamed and committed before the failure stay in the database, so the job
        # row reports the count that is actually there instead of zero.
        observed_before_failure = stream.inserted + stream.duplicate
        if finalize_job_row:
            failed_job = session.get(ScrapeJobMetadata, job_meta.id) or job_meta
            failed_job.status = "failed"
            if observed_before_failure:
                failed_job.result_count = observed_before_failure
            session.add(failed_job)
            session.commit()
        failure_data: dict[str, Any] = {
            "error": str(exc)[:500],
            "error_type": type(exc).__name__,
            "engine": collected_engine,
            "collected_before_failure": observed_before_failure,
        }
        # A GoEngineError carries the platform's own reason code, so a throttled run reads the
        # same here as it does for the Python engine: never "unknown", never a parse failure.
        details = getattr(exc, "details", None)
        if callable(details):
            failure_data.update(details())
        elif (cause := getattr(exc, "cause", None)) is not None:
            failure_data["cause"] = str(cause)
        if observed_before_failure:
            emit(
                EVENT_BUSINESSES_COLLECTED,
                message=f"{observed_before_failure} businesses collected before failure",
                data={
                    "observed": observed_before_failure,
                    "partial": True,
                    "engine": collected_engine,
                },
            )
        _emit(
            "job_failed" if finalize_job_row else "query_failed",
            workspace_id=workspace_id,
            job_id=job_meta.id,
            parent_job_id=job_meta.parent_id,
            message=f"query failed: {str(exc)[:300]}",
            data=failure_data,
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
