"""Celery tasks that drive bulk scrape parents (P12 / M2).

Two tasks, both idempotent under duplicate delivery:

``dispatch_parent``
    A single bounded pump. It takes a per-parent transaction-scoped advisory lock,
    reaps stale claims, computes how many children may start, claims exactly that many
    with ``FOR UPDATE SKIP LOCKED``, commits (releasing row locks and the advisory lock)
    and only then enqueues child tasks. Because the claim is the thing that reserves
    capacity, a duplicated pump either gets no lock or claims different rows — it can
    never run the same keyword twice (AC3).

``run_child_query``
    Executes exactly one keyword using the existing ``execute_scrape_job`` pipeline in
    bulk mode (``finalize_job_row=False``, ``defer_pipeline=True``). It first takes
    ownership of the child row; failing to do so means another task instance owns it, so
    the duplicate returns without scraping (AC3).

A short child-triggered re-pump keeps the queue flowing even if a pump is lost, and the
terminal latch in :func:`app.bulk.service.finalize_parent` guarantees the P10 pipeline
runs once per parent, including partial completion (AC8, AC9).
"""

import uuid
from typing import Any

from app.bulk.scheduling import BulkLimits
from app.bulk.service import (
    ClaimedQuery,
    claim_child_queries,
    complete_child,
    compute_capacity,
    count_global_running,
    count_job_businesses,
    fail_child,
    finalize_parent,
    has_queued_work,
    load_parent,
    mark_child_started,
    reap_stale_children,
    set_businesses_collected,
    try_acquire_parent_lock,
)
from app.core.config import get_settings
from app.core.db import get_session_factory
from app.core.logging import get_logger
from app.models.job import ScrapeJobMetadata
from app.monitoring.events import emit_event
from app.scraping.schemas import ScrapeJobSpec
from app.workers.celery_app import celery_app
from app.workers.pipeline import process_workspace_observations
from app.workers.scrape_tasks import execute_scrape_job

logger = get_logger("app.workers.bulk_tasks")

# Re-pumps triggered by a finishing child are near-immediate so throughput does not
# depend on the countdown; the pump loop itself backs off via settings.
_CHILD_PUMP_COUNTDOWN_SECONDS = 1


def schedule_dispatch(
    parent_id: str, workspace_id: str, *, countdown: int
) -> None:
    """Enqueue a pump, tolerating broker hiccups.

    A missed pump is not fatal: the next finishing child re-pumps, and the stale-claim
    reaper recovers children whose task was lost.
    """
    try:
        dispatch_parent.apply_async(
            args=[parent_id, workspace_id], countdown=countdown
        )
    except Exception as exc:  # noqa: BLE001 - broker unavailable must not lose state
        logger.error(
            "bulk_dispatch_scheduling_failed",
            parent_id=parent_id,
            error=str(exc),
        )


@celery_app.task(name="app.workers.bulk_tasks.dispatch_parent")
def dispatch_parent(parent_id: str, workspace_id: str) -> dict[str, Any]:
    """One bounded scheduling pass for a single parent job."""
    pid = uuid.UUID(parent_id)
    wid = uuid.UUID(workspace_id)
    limits = BulkLimits.from_settings(get_settings())
    claimed: list[ClaimedQuery] = []
    finalized: str | None = None
    remaining = 0

    session = get_session_factory()()
    try:
        if not try_acquire_parent_lock(session, parent_id=pid):
            session.rollback()
            return {"parent_id": parent_id, "dispatched": 0, "skipped": "another_dispatcher"}

        parent = load_parent(session, parent_id=pid, workspace_id=wid)
        if parent is None:
            session.rollback()
            return {"parent_id": parent_id, "dispatched": 0, "skipped": "not_found"}
        if parent.status == "cancelled":
            session.rollback()
            return {"parent_id": parent_id, "dispatched": 0, "skipped": "cancelled"}
        if parent.is_terminal:
            # A pump delivered after finalization must not reap/resurrect children.
            session.rollback()
            return {
                "parent_id": parent_id,
                "dispatched": 0,
                "skipped": "terminal",
                "status": parent.status,
            }

        recovered = 0
        if parent.running_count > 0:
            recovered = sum(
                reap_stale_children(
                    session, parent_id=pid, workspace_id=wid, limits=limits
                ).values()
            )
        session.flush()
        session.refresh(parent)

        capacity = compute_capacity(
            workspace_queued=parent.queued_count,
            workspace_running=parent.running_count,
            global_running=count_global_running(session),
            limits=limits,
        )
        if capacity > 0:
            claimed = claim_child_queries(
                session, parent_id=pid, workspace_id=wid, capacity=capacity
            )

        session.refresh(parent)
        remaining = parent.queued_count
        finalized = finalize_parent(session, parent_id=pid, workspace_id=wid)
        session.commit()
    except Exception as exc:  # noqa: BLE001
        session.rollback()
        logger.error("bulk_dispatch_failed", parent_id=parent_id, error=str(exc))
        schedule_dispatch(parent_id, workspace_id, countdown=limits.dispatch_countdown_seconds)
        return {"parent_id": parent_id, "dispatched": 0, "error": str(exc)}
    finally:
        session.close()

    if claimed:
        # Dedupe on the exact child set, so a duplicate delivery of this pump does not
        # publish the same batch twice.
        emit_event(
            workspace_id=wid,
            event_type="dispatch_batch",
            parent_job_id=pid,
            message=f"dispatched {len(claimed)} queries",
            data={"dispatched": len(claimed), "remaining_queued": remaining},
            dedupe_key=",".join(str(child.id) for child in claimed)[:200],
        )

    # Enqueue only after the claim transaction committed, otherwise a child task could
    # start before its row is visible as 'running' and lose its ownership claim.
    for child in claimed:
        run_child_query.delay(
            str(child.parent_id),
            str(child.id),
            str(child.workspace_id),
            child.attempt,
            child.max_attempts,
        )

    if finalized is not None:
        finalize_bulk_job.apply_async(args=[parent_id, workspace_id], countdown=0)
    elif remaining > 0:
        schedule_dispatch(
            parent_id, workspace_id, countdown=limits.dispatch_countdown_seconds
        )

    return {
        "parent_id": parent_id,
        "dispatched": len(claimed),
        "recovered": recovered,
        "remaining_queued": remaining,
        "finalized": finalized,
    }


@celery_app.task(bind=True, name="app.workers.bulk_tasks.run_child_query")
def run_child_query(
    self: Any,
    parent_id: str,
    child_id: str,
    workspace_id: str,
    attempt: int,
    max_attempts: int,
) -> dict[str, Any]:
    """Scrape exactly one keyword belonging to a bulk parent."""
    pid = uuid.UUID(parent_id)
    cid = uuid.UUID(child_id)
    wid = uuid.UUID(workspace_id)
    task_id = str(getattr(self.request, "id", None) or "")
    limits = BulkLimits.from_settings(get_settings())
    child = ClaimedQuery(
        id=cid,
        workspace_id=wid,
        parent_id=pid,
        keyword="",
        attempt=attempt,
        max_attempts=max_attempts,
    )

    session = get_session_factory()()
    try:
        owned = mark_child_started(session, child_id=cid, workspace_id=wid, task_id=task_id)
        session.commit()
        if not owned:
            logger.info("bulk_child_duplicate_delivery", child_id=child_id)
            return {"child_id": child_id, "status": "duplicate"}

        row = session.get(ScrapeJobMetadata, cid)
        parent = load_parent(session, parent_id=pid, workspace_id=wid)
        if row is None or parent is None or parent.is_terminal:
            # Nothing to do for a deleted child or a parent that already finished;
            # skipping here keeps the parent counters authoritative.
            session.rollback()
            return {"child_id": child_id, "status": "abandoned"}

        spec = ScrapeJobSpec.model_validate(
            {**dict(parent.job_settings), "workspace_id": str(wid), "keyword": row.keyword}
        )
        result = execute_scrape_job(
            spec,
            session=session,
            celery_task_id=task_id,
            job_metadata_id=child_id,
            source_job_id=child_id,
            finalize_job_row=False,
            defer_pipeline=True,
        )
        observed = int(result.get("observed", 0))
        completed = complete_child(
            session,
            child_id=cid,
            parent_id=pid,
            workspace_id=wid,
            task_id=task_id,
            result_count=observed,
        )
        finalized = finalize_parent(session, parent_id=pid, workspace_id=wid) if completed else None
        pending = has_queued_work(session, parent_id=pid, workspace_id=wid)
        session.commit()
    except Exception as exc:  # noqa: BLE001
        session.rollback()
        decision = fail_child(
            session, child=child, task_id=task_id, error=str(exc), limits=limits
        )
        finalized = finalize_parent(session, parent_id=pid, workspace_id=wid)
        pending = has_queued_work(session, parent_id=pid, workspace_id=wid)
        session.commit()
        emit_event(
            workspace_id=wid,
            event_type="query_requeued" if decision == "requeued" else "query_failed",
            job_id=child.id,
            parent_job_id=pid,
            message=(
                f"query requeued for attempt {attempt + 1}"
                if decision == "requeued"
                else f"query failed permanently after {attempt} attempts: {str(exc)[:200]}"
            ),
            data={
                "attempt": attempt,
                "decision": decision,
                "error": str(exc)[:400],
                "keyword": child.keyword,
            },
            level="warn" if decision == "requeued" else "error",
            dedupe_key=f"{task_id}:{decision}",
        )
        logger.warning(
            "bulk_child_failed",
            child_id=child_id,
            parent_id=parent_id,
            attempt=attempt,
            decision=decision,
            error=str(exc),
        )
        if finalized is not None:
            finalize_bulk_job.apply_async(args=[parent_id, workspace_id], countdown=0)
        elif decision == "requeued" or pending:
            schedule_dispatch(parent_id, workspace_id, countdown=_CHILD_PUMP_COUNTDOWN_SECONDS)
        return {"child_id": child_id, "status": "failed", "decision": decision}
    finally:
        session.close()

    if finalized is not None:
        finalize_bulk_job.apply_async(args=[parent_id, workspace_id], countdown=0)
    elif pending:
        schedule_dispatch(parent_id, workspace_id, countdown=_CHILD_PUMP_COUNTDOWN_SECONDS)

    return {
        "child_id": child_id,
        "status": "completed" if completed else "superseded",
        "result_count": observed,
    }


@celery_app.task(name="app.workers.bulk_tasks.finalize_bulk_job")
def finalize_bulk_job(parent_id: str, workspace_id: str) -> dict[str, Any]:
    """Run the P10 pipeline once for a terminal parent, then record businesses.

    Reached only from the finalization latch, so duplicate delivery cannot run the
    pipeline twice for the same completion (AC9). The drain loop is bounded so a very
    large backlog cannot pin a worker indefinitely; the platform's reprocess command or
    a later job will finish any residue.
    """
    pid = uuid.UUID(parent_id)
    wid = uuid.UUID(workspace_id)
    settings = get_settings()
    limits = BulkLimits.from_settings(settings)

    session = get_session_factory()()
    totals = {"normalized": 0, "linked_existing": 0, "classified": 0, "scored": 0, "failed": 0}
    passes = 0
    try:
        for _ in range(limits.pipeline_max_passes):
            passes += 1
            counters = process_workspace_observations(
                session,
                workspace_id=wid,
                limit=settings.bulk_pipeline_batch_size,
            )
            payload = counters.to_dict()
            for key, value in payload.items():
                totals[key] = int(totals.get(key, 0)) + int(value)
            if payload.get("normalized", 0) + payload.get("linked_existing", 0) == 0:
                break

        businesses = count_job_businesses(session, parent_id=pid, workspace_id=wid)
        set_businesses_collected(
            session, parent_id=pid, workspace_id=wid, count=businesses
        )
        session.commit()
    except Exception as exc:  # noqa: BLE001
        session.rollback()
        logger.error("bulk_finalize_failed", parent_id=parent_id, error=str(exc))
        return {"parent_id": parent_id, "status": "error", "error": str(exc)}
    finally:
        session.close()

    # The pipeline session is closed at this point, so read the parent row in its own
    # short session; monitoring never reuses the caller's transaction.
    parent_row = None
    monitor_session = None
    try:
        monitor_session = get_session_factory()()
        parent_row = load_parent(monitor_session, parent_id=pid, workspace_id=wid)
    except Exception:  # noqa: BLE001 - monitoring only
        parent_row = None
    finally:
        if monitor_session is not None:
            monitor_session.close()
    if parent_row is not None:
        terminal = str(parent_row.status)
        emit_event(
            workspace_id=wid,
            event_type="job_failed" if terminal == "failed" else "job_completed",
            parent_job_id=pid,
            message=f"bulk job {terminal}: {businesses} businesses collected",
            data={
                "status": terminal,
                "businesses_collected": businesses,
                "pipeline_passes": passes,
                "total_keywords": int(getattr(parent_row, "total_keywords", 0) or 0),
                "completed_count": int(getattr(parent_row, "completed_count", 0) or 0),
                "failed_count": int(getattr(parent_row, "failed_count", 0) or 0),
            },
            level="error" if terminal == "failed" else "info",
            dedupe_key=f"{parent_id}:pipeline_done",
        )

    logger.info(
        "bulk_job_pipeline_completed",
        parent_id=parent_id,
        workspace_id=workspace_id,
        passes=passes,
        businesses=businesses,
        **totals,
    )
    return {
        "parent_id": parent_id,
        "status": "pipeline_done",
        "passes": passes,
        "businesses_collected": businesses,
        **totals,
    }
