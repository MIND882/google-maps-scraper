"""Live monitoring endpoints: workspace snapshots plus a resumable SSE stream (P14 L2).

Read-only by design. Every number comes from the counters and events the workers already
persist (``app.monitoring``), so a refresh, a second browser tab, or an API process restart all
agree — there is no in-memory subscriber registry to rebuild and nothing to warm up.

Two constraints shape this module:

* **The stream owns its sessions.** FastAPI exits a ``Depends(get_db)`` generator before the
  response body is streamed, so the long-lived generator opens one short session per poll
  instead. A slow read can never pin a connection for the life of the stream.
* **``EventSource`` cannot send headers.** Snapshot endpoints use normal Bearer/API-key auth;
  the stream additionally accepts a short-lived, workspace-scoped ticket minted by
  ``POST /monitor/ticket`` and carried in the query string.
"""

import json
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth.deps import AuthContext, get_auth_context, require_workspace_access
from app.auth.security import TokenError, create_stream_ticket, decode_token
from app.core.config import get_settings
from app.core.db import get_db, get_session_factory
from app.models.bulk_job import BulkScrapeJob
from app.models.job import ScrapeJobMetadata
from app.models.monitoring import ScrapeJobEvent
from app.monitoring.events import event_to_payload, latest_seq, read_events
from app.monitoring.heartbeat import list_workers
from app.monitoring.progress import (
    TERMINAL_CHILD_STATUSES,
    TERMINAL_PARENT_STATUSES,
    derive_parent_progress,
    derive_single_progress,
    load_progress,
)

router = APIRouter(tags=["monitoring"])

# Enough for a fleet far larger than any single-host worker pool; list_workers clamps to 200.
WORKER_READ_LIMIT = 200


# --------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------


def _guard_enabled() -> Any:
    settings = get_settings()
    if not settings.monitor_enabled:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="monitoring is disabled (MONITOR_ENABLED=false)",
        )
    return settings


def _is_terminal(status_value: str | None) -> bool:
    return status_value in TERMINAL_PARENT_STATUSES or status_value in TERMINAL_CHILD_STATUSES


def _sse(event: str, data: dict[str, Any], *, event_id: int | None = None) -> str:
    """One SSE frame. The ``id:`` line is what lets the browser resume from the right cursor."""
    lines = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event}")
    lines.append(f"data: {json.dumps(data, separators=(',', ':'), default=str)}")
    return "\n".join(lines) + "\n\n"


def _resolve_cursor(
    request: Request,
    after_seq: int | None,
    *,
    db: Session,
    workspace_id: uuid.UUID,
    job_id: uuid.UUID | None,
    parent_job_id: uuid.UUID | None,
) -> int:
    """Reconnect position: the protocol header wins, then an explicit query value.

    ``Last-Event-ID`` is resent automatically by ``EventSource`` on every reconnect, which is
    what makes replay exact — no duplicates, no gap — across a dropped connection, a page
    refresh, or an API restart.
    """
    raw = request.headers.get("last-event-id")
    if raw is not None:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            value = -1
        if value >= 0:
            return value
    if after_seq is not None:
        return max(0, after_seq)
    # First connect with no stated position: start at "now" rather than dumping history the
    # client has not seen or guessing where it left off.
    return latest_seq(db, workspace_id=workspace_id, job_id=job_id, parent_job_id=parent_job_id)


def _stream_auth(
    request: Request, ticket: str | None, db: Session, workspace_id: uuid.UUID
) -> AuthContext:
    """Header auth first (API clients), ticket second (browser ``EventSource``)."""
    authorization = request.headers.get("authorization")
    api_key = request.headers.get("x-api-key")
    if authorization or api_key:
        auth = get_auth_context(
            authorization=authorization,
            x_api_key=api_key,
            x_workspace_id=request.headers.get("x-workspace-id"),
            db=db,
        )
        require_workspace_access(workspace_id, auth, db)
        return auth

    raw = ticket or request.query_params.get("ticket")
    if not raw:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="authentication required (bearer token, X-API-Key or ?ticket=)",
        )
    try:
        payload = decode_token(raw, expected_type="stream")
    except TokenError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail=f"invalid stream ticket: {exc}"
        ) from exc
    bound = payload.get("wid")
    if not bound:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="stream ticket is not workspace-scoped",
        )
    if uuid.UUID(str(bound)) != workspace_id:
        # Isolation: a ticket minted for workspace A must not stream workspace B, even when the
        # caller knows one of B's job ids. Membership is still checked against the database.
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="stream ticket belongs to another workspace",
        )
    auth = AuthContext(user_id=int(payload["sub"]), workspace_id=workspace_id)
    require_workspace_access(workspace_id, auth, db)
    return auth


def _scope(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    job_id: uuid.UUID | None,
    parent_id: uuid.UUID | None,
) -> tuple[uuid.UUID | None, uuid.UUID | None]:
    """Prove the named job lives in this workspace, then return its event scope.

    Events are filtered by ``workspace_id`` in SQL, but this check is what turns a foreign
    job id into a 404 instead of a silently empty stream.
    """
    if parent_id is not None:
        found = db.execute(
            select(BulkScrapeJob.id).where(
                BulkScrapeJob.id == parent_id, BulkScrapeJob.workspace_id == workspace_id
            )
        ).scalar_one_or_none()
        if found is None:
            raise HTTPException(status_code=404, detail="job not found in this workspace")
        return None, parent_id
    if job_id is not None:
        found = db.execute(
            select(ScrapeJobMetadata.id).where(
                ScrapeJobMetadata.id == job_id,
                ScrapeJobMetadata.workspace_id == workspace_id,
            )
        ).scalar_one_or_none()
        if found is None:
            raise HTTPException(status_code=404, detail="job not found in this workspace")
        return job_id, None
    return None, None


def _worker_dicts(db: Session, settings: Any) -> list[dict[str, Any]]:
    return [
        w.to_dict()
        for w in list_workers(
            db, stale_seconds=settings.monitor_worker_stale_seconds, limit=WORKER_READ_LIMIT
        )
    ]


def _engine_state(settings: Any) -> dict[str, Any]:
    """Go engine availability as this process can observe it — no database involved.

    ``probe`` shells out to the binary once and caches the answer, so the dashboard poll costs
    nothing after the first hit. The whole thing is wrapped: a missing or broken engine is
    *reported*, and must never turn into a 500 on a monitoring endpoint.
    """
    try:
        from app.scraping.goengine import binary as go_binary

        probed = go_binary.probe(settings)
        selected = go_binary.resolve_engine(settings)
    except Exception as exc:  # noqa: BLE001 - monitoring reports, it never fails the caller
        return {
            "configured": getattr(settings, "scrape_engine", "unknown"),
            "selected": "python",
            "available": False,
            "error": f"engine probe failed: {type(exc).__name__}: {str(exc)[:200]}",
        }
    return {
        "configured": settings.scrape_engine,
        "selected": selected,
        "available": probed.available,
        "binary": probed.path or "",
        "version": probed.version,
        "error": probed.error,
        "timeout_seconds": settings.go_engine_timeout_seconds,
        "concurrency": settings.go_engine_concurrency,
        "fallback_to_python": settings.go_engine_fallback_to_python,
    }


@router.get("/monitor/engine")
def monitor_engine(
    workspace_id: uuid.UUID,
    auth: AuthContext = Depends(get_auth_context),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
) -> dict[str, Any]:
    """Engine availability plus what the workers actually reported running it (P15).

    Split out of ``/monitor/summary`` on purpose: the summary is polled every few seconds, while
    these two aggregates only need refreshing when something finished. The availability half is
    live (does the binary answer ``-version``); the run half is read from the durable event
    stream, so it survives an API restart and needs no new table.
    """
    settings = _guard_enabled()
    require_workspace_access(workspace_id, auth, db)
    today = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)

    # One grouped query for both dimensions instead of two round-trips: a status breakdown plus
    # how many of those runs ended by handing the job to the Python engine.
    status_rows = db.execute(
        select(
            ScrapeJobEvent.data["status"].as_string(),
            ScrapeJobEvent.data["fallback"].as_string(),
            func.count(),
        )
        .where(
            ScrapeJobEvent.workspace_id == workspace_id,
            ScrapeJobEvent.event_type == "engine_reported",
            ScrapeJobEvent.created_at >= today,
        )
        .group_by(
            ScrapeJobEvent.data["status"].as_string(),
            ScrapeJobEvent.data["fallback"].as_string(),
        )
    ).all()
    last = db.execute(
        select(ScrapeJobEvent)
        .where(
            ScrapeJobEvent.workspace_id == workspace_id,
            ScrapeJobEvent.event_type == "engine_reported",
        )
        .order_by(ScrapeJobEvent.seq.desc())
        .limit(1)
    ).scalar_one_or_none()

    runs: dict[str, int] = {}
    fallbacks = 0
    for key, fell_back, value in status_rows:
        # Rows arrive as loosely typed objects (JSONB projections plus a COUNT), so the count is
        # coerced through str: int(object) is a type error and int(None) is a crash.
        count = int(str(value or 0))
        name = str(key or "unknown")
        runs[name] = runs.get(name, 0) + count
        if str(fell_back or "").lower() == "true":
            fallbacks += count
    total = sum(runs.values())
    return {
        "workspace_id": str(workspace_id),
        "generated_at": datetime.now(UTC).isoformat(),
        "state": _engine_state(settings),
        "runs_today": total,
        "runs_by_status": runs,
        # Anything Google refused to answer: 429/503/504, challenge pages, consent walls.
        "throttled": sum(
            count for status, count in runs.items() if status in {"rate_limited", "blocked"}
        ),
        "cancelled": runs.get("cancelled", 0),
        "timeouts": runs.get("timeout", 0),
        "crashed": runs.get("engine_crashed", 0) + runs.get("engine_error", 0),
        "fallbacks": fallbacks,
        "last_run": event_to_payload(last) if last is not None else None,
    }


# --------------------------------------------------------------------------------------
# Snapshot endpoints
# --------------------------------------------------------------------------------------


@router.get("/monitor/summary")
def monitor_summary(
    workspace_id: uuid.UUID,
    auth: AuthContext = Depends(get_auth_context),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
) -> dict[str, Any]:
    """Workspace counters: jobs by status, businesses collected, queries, workers, activity."""
    settings = _guard_enabled()
    require_workspace_access(workspace_id, auth, db)

    # Two grouped queries instead of one per status: the response must not scale with N.
    parents = {
        str(row[0]): int(row[1] or 0)
        for row in db.execute(
            select(BulkScrapeJob.status, func.count(BulkScrapeJob.id))
            .where(BulkScrapeJob.workspace_id == workspace_id)
            .group_by(BulkScrapeJob.status)
        ).all()
    }
    singles = {
        str(row[0]): int(row[1] or 0)
        for row in db.execute(
            select(ScrapeJobMetadata.status, func.count(ScrapeJobMetadata.id))
            .where(
                ScrapeJobMetadata.workspace_id == workspace_id,
                ScrapeJobMetadata.parent_id.is_(None),
            )
            .group_by(ScrapeJobMetadata.status)
        ).all()
    }
    collected = (
        db.execute(
            select(func.coalesce(func.sum(BulkScrapeJob.businesses_collected), 0)).where(
                BulkScrapeJob.workspace_id == workspace_id
            )
        ).scalar_one()
        or 0
    )
    collected += (
        db.execute(
            select(func.coalesce(func.sum(ScrapeJobMetadata.result_count), 0)).where(
                ScrapeJobMetadata.workspace_id == workspace_id,
                ScrapeJobMetadata.parent_id.is_(None),
            )
        ).scalar_one()
        or 0
    )
    totals = db.execute(
        select(
            func.coalesce(func.sum(BulkScrapeJob.total_keywords), 0),
            func.coalesce(func.sum(BulkScrapeJob.completed_count), 0),
            func.coalesce(func.sum(BulkScrapeJob.failed_count), 0),
            func.coalesce(func.sum(BulkScrapeJob.running_count), 0),
            func.coalesce(func.sum(BulkScrapeJob.queued_count), 0),
        ).where(BulkScrapeJob.workspace_id == workspace_id)
    ).one()
    workers = _worker_dicts(db, settings)
    day_start = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    events_today = (
        db.execute(
            select(func.count())
            .select_from(ScrapeJobEvent)
            .where(
                ScrapeJobEvent.workspace_id == workspace_id,
                ScrapeJobEvent.created_at >= day_start,
            )
        ).scalar_one()
        or 0
    )

    return {
        "workspace_id": str(workspace_id),
        "generated_at": datetime.now(UTC).isoformat(),
        "jobs": {
            "total": sum(parents.values()) + sum(singles.values()),
            "by_status_bulk": parents,
            "by_status_single": singles,
            "running": parents.get("running", 0) + singles.get("running", 0),
            "queued": parents.get("queued", 0) + singles.get("queued", 0),
            "completed": parents.get("completed", 0) + singles.get("completed", 0),
            "partial": parents.get("partial", 0),
            "failed": parents.get("failed", 0) + singles.get("failed", 0),
            "cancelled": parents.get("cancelled", 0) + singles.get("cancelled", 0),
        },
        "businesses_collected": int(collected),
        # Query counters come from the parent row's atomic columns, never from a broker depth.
        "queries": {
            "total": int(totals[0] or 0),
            "completed": int(totals[1] or 0),
            "failed": int(totals[2] or 0),
            "active": int(totals[3] or 0),
            "queued": int(totals[4] or 0),
        },
        "workers": {
            "total": len(workers),
            "online": sum(1 for w in workers if w["live"]),
            "offline": sum(1 for w in workers if not w["live"]),
        },
        "events_today": int(events_today),
        "stale_seconds": settings.monitor_worker_stale_seconds,
        # Availability only: the run aggregates live on /monitor/engine, which the dashboard
        # refreshes on a slower tick than this one.
        "engine": _engine_state(settings),
    }


@router.get("/monitor/jobs")
def monitor_jobs(
    workspace_id: uuid.UUID,
    limit: int | None = Query(default=None, ge=1, le=200),
    auth: AuthContext = Depends(get_auth_context),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
) -> list[dict[str, Any]]:
    """Recent jobs with derived progress: one query per table, no per-row lookups."""
    settings = _guard_enabled()
    require_workspace_access(workspace_id, auth, db)
    cap = limit or settings.monitor_jobs_list_limit

    parents = db.execute(
        select(BulkScrapeJob)
        .where(BulkScrapeJob.workspace_id == workspace_id)
        .order_by(BulkScrapeJob.created_at.desc())
        .limit(cap)
    ).scalars()
    singles = db.execute(
        select(ScrapeJobMetadata)
        .where(
            ScrapeJobMetadata.workspace_id == workspace_id,
            ScrapeJobMetadata.parent_id.is_(None),
        )
        .order_by(ScrapeJobMetadata.created_at.desc())
        .limit(cap)
    ).scalars()

    rows: list[dict[str, Any]] = []
    for parent in parents:
        rows.append(
            {
                **derive_parent_progress(parent).to_dict(),
                "label": parent.name or f"{parent.total_keywords} keywords",
                "created_at": parent.created_at.isoformat() if parent.created_at else None,
                "started_at": parent.started_at.isoformat() if parent.started_at else None,
                "finished_at": parent.finished_at.isoformat() if parent.finished_at else None,
            }
        )
    for single in singles:
        rows.append(
            {
                **derive_single_progress(single).to_dict(),
                "label": single.keyword,
                "created_at": single.created_at.isoformat() if single.created_at else None,
                "started_at": single.started_at.isoformat() if single.started_at else None,
                "finished_at": single.finished_at.isoformat() if single.finished_at else None,
            }
        )
    rows.sort(key=lambda r: r.get("created_at") or "", reverse=True)
    return rows[:cap]


@router.get("/monitor/jobs/{job_id}")
def monitor_job_detail(
    job_id: uuid.UUID,
    workspace_id: uuid.UUID,
    events: int = Query(default=50, ge=1, le=500),
    auth: AuthContext = Depends(get_auth_context),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
) -> dict[str, Any]:
    """One job: derived progress, its persisted event tail, and the worker fleet."""
    settings = _guard_enabled()
    require_workspace_access(workspace_id, auth, db)
    _scope(db, workspace_id=workspace_id, job_id=job_id, parent_id=None)

    progress = load_progress(db, workspace_id=workspace_id, job_id=job_id)
    if progress is None:
        raise HTTPException(status_code=404, detail="job not found in this workspace")
    tail = read_events(
        db,
        workspace_id=workspace_id,
        job_id=job_id,
        limit=min(events, settings.monitor_sse_batch_size),
    )
    return {
        "progress": progress.to_dict(),
        "terminal": _is_terminal(progress.status),
        "cursor": tail[-1].seq if tail else 0,
        "events": [event_to_payload(e) for e in tail],
        "workers": _worker_dicts(db, settings),
    }


@router.get("/monitor/workers")
def monitor_workers(
    workspace_id: uuid.UUID,
    auth: AuthContext = Depends(get_auth_context),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
) -> dict[str, Any]:
    """Worker liveness, classified by the database clock rather than this process's."""
    settings = _guard_enabled()
    require_workspace_access(workspace_id, auth, db)
    workers = _worker_dicts(db, settings)
    return {
        "stale_seconds": settings.monitor_worker_stale_seconds,
        "online": sum(1 for w in workers if w["live"]),
        "offline": sum(1 for w in workers if not w["live"]),
        "workers": workers,
    }


# --------------------------------------------------------------------------------------
# Stream ticket
# --------------------------------------------------------------------------------------


@router.post("/monitor/ticket")
def monitor_ticket(
    workspace_id: uuid.UUID,
    auth: AuthContext = Depends(get_auth_context),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
) -> dict[str, Any]:
    """Short-lived read credential for ``EventSource``, which cannot send a header.

    Scoped to one workspace, minted for the calling user, and checked against workspace
    membership again on every stream open — so revoking membership stops the stream even
    while a ticket is still unexpired.
    """
    settings = _guard_enabled()
    require_workspace_access(workspace_id, auth, db)
    return {
        "ticket": create_stream_ticket(
            auth.user_id,
            workspace_id=str(workspace_id),
            ttl_seconds=settings.monitor_stream_ticket_ttl_seconds,
        ),
        "expires_in": settings.monitor_stream_ticket_ttl_seconds,
    }


# --------------------------------------------------------------------------------------
# SSE
# --------------------------------------------------------------------------------------


def _job_status(
    session: Session, *, job_id: uuid.UUID | None, parent_job_id: uuid.UUID | None
) -> str | None:
    if parent_job_id is not None:
        return session.execute(
            select(BulkScrapeJob.status).where(BulkScrapeJob.id == parent_job_id)
        ).scalar_one_or_none()
    if job_id is not None:
        return session.execute(
            select(ScrapeJobMetadata.status).where(ScrapeJobMetadata.id == job_id)
        ).scalar_one_or_none()
    return None


def _event_stream(
    *,
    workspace_id: uuid.UUID,
    job_id: uuid.UUID | None,
    parent_job_id: uuid.UUID | None,
    cursor: int,
    session_factory: Any,
    poll_seconds: float,
    batch: int,
    max_seconds: int,
    keepalive_polls: int,
) -> Iterator[str]:
    """Replay persisted events after ``cursor``, then tail the table.

    Job-scoped streams end with ``event: done`` once the job is terminal *and* drained, so the
    client stops reconnecting at the end of a run. Workspace streams never self-terminate:
    they end with ``event: renew`` when the window elapses, which also lets an expired ticket
    be replaced. Reads are cheap ``WHERE seq > cursor`` index walks, so concurrent dashboards
    cost one query each per poll interval — no server-side fan-out state.
    """
    started = time.monotonic()
    last_id = cursor
    idle_polls = 0
    yield _sse("ready", {"cursor": cursor, "job_id": str(job_id) if job_id else None})

    while True:
        try:
            with session_factory() as session:
                rows = read_events(
                    session,
                    workspace_id=workspace_id,
                    job_id=job_id,
                    parent_job_id=parent_job_id,
                    after_seq=last_id,
                    limit=batch,
                )
                payloads = [event_to_payload(e) for e in rows]
                status_value = (
                    _job_status(session, job_id=job_id, parent_job_id=parent_job_id)
                    if not payloads
                    else None
                )
        except Exception as exc:  # noqa: BLE001 - a failed read must not hang the client
            yield _sse("stream_error", {"detail": f"{type(exc).__name__}: {exc}"[:300]})
            return

        for payload in payloads:
            last_id = int(payload["seq"])
            idle_polls = 0
            yield _sse(str(payload["type"]), payload, event_id=last_id)

        if payloads:
            continue  # drain the backlog before sleeping, so replay is not rate-limited

        if _is_terminal(status_value):
            yield _sse("done", {"cursor": last_id, "status": status_value})
            return
        if time.monotonic() - started > max_seconds:
            yield _sse("renew", {"cursor": last_id, "reason": "stream_window_elapsed"})
            return

        idle_polls += 1
        time.sleep(poll_seconds)
        if idle_polls % max(1, keepalive_polls) == 0:
            # A comment frame: keeps proxies from closing an idle stream, parses to nothing.
            yield ": keep-alive\n\n"


def _stream_response(
    request: Request,
    db: Session,
    *,
    workspace_id: uuid.UUID,
    job_id: uuid.UUID | None,
    parent_job_id: uuid.UUID | None,
    after_seq: int | None,
) -> StreamingResponse:
    settings = get_settings()
    cursor = _resolve_cursor(
        request,
        after_seq,
        db=db,
        workspace_id=workspace_id,
        job_id=job_id,
        parent_job_id=parent_job_id,
    )
    return StreamingResponse(
        _event_stream(
            workspace_id=workspace_id,
            job_id=job_id,
            parent_job_id=parent_job_id,
            cursor=cursor,
            session_factory=get_session_factory(),
            poll_seconds=settings.monitor_sse_poll_seconds,
            batch=settings.monitor_sse_batch_size,
            max_seconds=settings.monitor_sse_max_seconds,
            keepalive_polls=settings.monitor_sse_keepalive_polls,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            # nginx must not buffer the stream; without this a proxied dashboard stalls.
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/monitor/jobs/{job_id}/events")
def monitor_job_events(
    request: Request,
    job_id: uuid.UUID,
    workspace_id: uuid.UUID,
    after_seq: int | None = Query(default=None, ge=0),
    ticket: str | None = Query(default=None),
    db: Session = Depends(get_db),  # noqa: B008
) -> StreamingResponse:
    """SSE for one job (single-keyword row or bulk child)."""
    _guard_enabled()
    _stream_auth(request, ticket, db, workspace_id)
    scoped_job, scoped_parent = _scope(
        db, workspace_id=workspace_id, job_id=job_id, parent_id=None
    )
    return _stream_response(
        request,
        db,
        workspace_id=workspace_id,
        job_id=scoped_job,
        parent_job_id=scoped_parent,
        after_seq=after_seq,
    )


@router.get("/monitor/parents/{parent_id}/events")
def monitor_parent_events(
    request: Request,
    parent_id: uuid.UUID,
    workspace_id: uuid.UUID,
    after_seq: int | None = Query(default=None, ge=0),
    ticket: str | None = Query(default=None),
    db: Session = Depends(get_db),  # noqa: B008
) -> StreamingResponse:
    """SSE for a bulk parent and, through ``parent_job_id``, all of its children."""
    _guard_enabled()
    _stream_auth(request, ticket, db, workspace_id)
    scoped_job, scoped_parent = _scope(
        db, workspace_id=workspace_id, job_id=None, parent_id=parent_id
    )
    return _stream_response(
        request,
        db,
        workspace_id=workspace_id,
        job_id=scoped_job,
        parent_job_id=scoped_parent,
        after_seq=after_seq,
    )


@router.get("/monitor/events")
def monitor_workspace_events(
    request: Request,
    workspace_id: uuid.UUID,
    after_seq: int | None = Query(default=None, ge=0),
    ticket: str | None = Query(default=None),
    db: Session = Depends(get_db),  # noqa: B008
) -> StreamingResponse:
    """Workspace-wide SSE: one feed for every job and worker running concurrently."""
    _guard_enabled()
    auth = _stream_auth(request, ticket, db, workspace_id)
    require_workspace_access(workspace_id, auth, db)
    return _stream_response(
        request,
        db,
        workspace_id=workspace_id,
        job_id=None,
        parent_job_id=None,
        after_seq=after_seq,
    )
