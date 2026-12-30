"""Queue-based child scheduling for bulk scrape jobs (P12 / M2).

PostgreSQL is the queue authority. Every state transition is a single conditional
statement, and a parent's progress counters are only ever mutated by the transaction
that actually won the corresponding child transition. That pairing is what makes the
scheduler safe under duplicate Celery delivery and concurrent workers:

* claiming uses ``SELECT ... FOR UPDATE SKIP LOCKED`` so two dispatchers can never
  hand out the same child query (AC1);
* completion/failure/reaper updates are *owner-guarded* (``status = 'running' AND
  celery_task_id = :task_id``), so a lost worker cannot overwrite newer state and its
  counter delta is skipped along with the update (AC2, AC6, AC7);
* counter deltas are expressions (``col + :delta`` / ``GREATEST(col + :delta, 0)``),
  never read-modify-write in Python (AC2);
* finalization is a latch: exactly one caller can move the parent out of
  ``('queued','running')``, and only that caller triggers the P10 pipeline (AC8, AC9).

Legacy single-keyword jobs always have ``parent_id IS NULL`` and never pass through
this module.
"""

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import String, case, func, insert, or_, select, update
from sqlalchemy.orm import Session

from app.bulk.scheduling import BulkLimits, retry_delay_seconds
from app.core.logging import get_logger
from app.models.bulk_job import BulkScrapeJob
from app.models.job import ScrapeJobMetadata
from app.models.raw import RawObservation

logger = get_logger("app.bulk.service")

# Child states (unchanged vocabulary from P8/P10: queued | running | completed | failed).
CHILD_QUEUED = "queued"
CHILD_RUNNING = "running"
CHILD_COMPLETED = "completed"
CHILD_FAILED = "failed"
CHILD_CANCELLED = "cancelled"

PARENT_ACTIVE_STATUSES = ("queued", "running")


@dataclass(frozen=True, slots=True)
class ClaimedQuery:
    """One child query handed to a worker, with the attempt number it owns."""

    id: uuid.UUID
    workspace_id: uuid.UUID
    parent_id: uuid.UUID
    keyword: str
    attempt: int
    max_attempts: int


@dataclass(frozen=True, slots=True)
class ParentProgress:
    """Requirement 8 payload: total / queued / running / completed / failed / collected."""

    id: uuid.UUID
    workspace_id: uuid.UUID
    status: str
    total_keywords: int
    queued_count: int
    running_count: int
    completed_count: int
    failed_count: int
    businesses_collected: int
    requests_planned: int
    progress_percent: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": str(self.id),
            "workspace_id": str(self.workspace_id),
            "status": self.status,
            "total_keywords": self.total_keywords,
            "queued_count": self.queued_count,
            "running_count": self.running_count,
            "completed_count": self.completed_count,
            "failed_count": self.failed_count,
            "businesses_collected": self.businesses_collected,
            "requests_planned": self.requests_planned,
            "progress_percent": self.progress_percent,
        }


def _utcnow() -> datetime:
    return datetime.now(UTC)


def parent_lock_key(parent_id: uuid.UUID) -> int:
    """Stable bigint derived from the parent UUID for pg advisory locks.

    ``hash()`` must never be used here: it is salted per process, so different workers
    would lock different keys for the same parent.
    """
    return int(parent_id.hex[:15], 16)


def try_acquire_parent_lock(session: Session, *, parent_id: uuid.UUID) -> bool:
    """Take a transaction-scoped advisory lock for one parent dispatcher.

    Returns False when another dispatcher is already running for this parent, which is
    how duplicate Celery delivery of ``dispatch_parent`` becomes a harmless no-op.
    """
    result = session.execute(
        select(func.pg_try_advisory_xact_lock(parent_lock_key(parent_id)))
    )
    return bool(result.scalar())


# --------------------------------------------------------------------------- #
# Capacity planning (pure, unit-testable)
# --------------------------------------------------------------------------- #


def compute_capacity(
    *,
    workspace_queued: int,
    workspace_running: int,
    global_running: int,
    limits: BulkLimits,
) -> int:
    """How many children may be claimed right now without exceeding any limit.

    Enforces workspace concurrency, platform-wide concurrency and the per-iteration
    batch ceiling, so the number of live scrape sessions never grows with the keyword
    count (requirement 7).
    """
    if workspace_queued <= 0:
        return 0
    workspace_slots = max(0, limits.workspace_concurrency - workspace_running)
    global_slots = max(0, limits.global_concurrency - global_running)
    return max(
        0,
        min(workspace_slots, global_slots, limits.query_batch_size, workspace_queued),
    )


def decide_parent_status(*, completed_count: int, failed_count: int) -> str:
    """Terminal parent status derived from child outcomes (partial completion aware)."""
    if failed_count <= 0:
        return "completed"
    if completed_count <= 0:
        return "failed"
    return "partial"


def child_failure_decision(
    *, attempt: int, max_attempts: int
) -> str:
    """'requeued' keeps the child retryable; 'failed' exhausts it (requirement 10)."""
    return "requeued" if attempt < max_attempts else "failed"


# --------------------------------------------------------------------------- #
# Job creation
# --------------------------------------------------------------------------- #


def create_bulk_job(
    session: Session,
    *,
    workspace_id: uuid.UUID,
    keywords: Sequence[str],
    job_settings: Mapping[str, Any],
    limits: BulkLimits,
    api_key_id: int | None = None,
    name: str = "",
    cells_per_keyword: int = 1,
) -> BulkScrapeJob:
    """Persist a parent job and one child row per validated keyword.

    Children are inserted with a single batched statement: a 5,000 keyword submission
    must not cost 5,000 round trips.
    """
    if not keywords:
        raise ValueError("cannot create a bulk job with zero keywords")

    parent = BulkScrapeJob(
        workspace_id=workspace_id,
        api_key_id=api_key_id,
        name=name,
        status="queued",
        total_keywords=len(keywords),
        queued_count=len(keywords),
        running_count=0,
        completed_count=0,
        failed_count=0,
        businesses_collected=0,
        requests_planned=len(keywords) * max(1, cells_per_keyword),
        job_settings=dict(job_settings),
    )
    session.add(parent)
    session.flush()

    payload = [
        {
            "id": uuid.uuid4(),
            "workspace_id": workspace_id,
            "api_key_id": api_key_id,
            "keyword": keyword,
            "status": CHILD_QUEUED,
            "result_count": 0,
            "parent_id": parent.id,
            "sort_order": index,
            "attempts": 0,
            "max_attempts": limits.max_attempts,
            "requests_planned": max(1, cells_per_keyword),
            "created_at": _utcnow(),
        }
        for index, keyword in enumerate(keywords)
    ]
    session.execute(insert(ScrapeJobMetadata), payload)
    session.flush()
    logger.info(
        "bulk_job_created",
        workspace_id=str(workspace_id),
        parent_id=str(parent.id),
        keywords=len(keywords),
        requests_planned=parent.requests_planned,
    )
    return parent


# --------------------------------------------------------------------------- #
# Claiming
# --------------------------------------------------------------------------- #


def claim_child_queries(
    session: Session,
    *,
    parent_id: uuid.UUID,
    workspace_id: uuid.UUID,
    capacity: int,
    now: datetime | None = None,
) -> list[ClaimedQuery]:
    """Atomically move up to ``capacity`` queued children to ``running``.

    ``FOR UPDATE SKIP LOCKED`` makes concurrent dispatchers pick disjoint rows instead
    of blocking on, or stealing, each other's claims. The parent counters are bumped
    only for rows this statement actually won, so nothing can be double counted.
    """
    if capacity <= 0:
        return []

    moment = now or _utcnow()
    candidates = (
        select(ScrapeJobMetadata.id)
        .where(
            ScrapeJobMetadata.parent_id == parent_id,
            ScrapeJobMetadata.workspace_id == workspace_id,
            ScrapeJobMetadata.status == CHILD_QUEUED,
            or_(
                ScrapeJobMetadata.next_retry_at.is_(None),
                ScrapeJobMetadata.next_retry_at <= moment,
            ),
        )
        .order_by(ScrapeJobMetadata.sort_order)
        .limit(capacity)
        .with_for_update(skip_locked=True)
    )

    stmt = (
        update(ScrapeJobMetadata)
        .where(ScrapeJobMetadata.id.in_(candidates))
        .values(
            status=CHILD_RUNNING,
            started_at=moment,
            # Ownership is established by run_child_query, not here: a claimed row that
            # never reaches a worker is recovered by the stale-claim reaper.
            celery_task_id=None,
            attempts=ScrapeJobMetadata.attempts + 1,
        )
        .returning(
            ScrapeJobMetadata.id,
            ScrapeJobMetadata.workspace_id,
            ScrapeJobMetadata.keyword,
            ScrapeJobMetadata.attempts,
            ScrapeJobMetadata.max_attempts,
        )
    )

    rows = session.execute(stmt).all()
    if not rows:
        return []

    _bump_parent(
        session,
        parent_id=parent_id,
        workspace_id=workspace_id,
        queued_delta=-len(rows),
        running_delta=len(rows),
        activate=True,
    )
    return [
        ClaimedQuery(
            id=row[0],
            workspace_id=row[1],
            parent_id=parent_id,
            keyword=row[2],
            attempt=row[3],
            max_attempts=row[4],
        )
        for row in rows
    ]


def count_global_running(session: Session) -> int:
    """Platform-wide in-flight children (uses the partial ``status='running'`` index)."""
    result = session.execute(
        select(func.count())
        .select_from(ScrapeJobMetadata)
        .where(
            ScrapeJobMetadata.status == CHILD_RUNNING,
            ScrapeJobMetadata.parent_id.is_not(None),
        )
    )
    return int(result.scalar() or 0)


# --------------------------------------------------------------------------- #
# Ownership + terminal transitions
# --------------------------------------------------------------------------- #


def mark_child_started(
    session: Session, *, child_id: uuid.UUID, workspace_id: uuid.UUID, task_id: str
) -> bool:
    """Claim ownership of an already-running child for this task instance.

    Returns False (duplicate delivery / lost race) when another task instance owns it,
    which is the guard that stops the same keyword being scraped twice.
    """
    if not task_id:
        return False
    stmt = (
        update(ScrapeJobMetadata)
        .where(
            ScrapeJobMetadata.id == child_id,
            ScrapeJobMetadata.workspace_id == workspace_id,
            ScrapeJobMetadata.parent_id.is_not(None),
            ScrapeJobMetadata.status == CHILD_RUNNING,
            ScrapeJobMetadata.celery_task_id.is_(None),
        )
        .values(celery_task_id=task_id)
    )
    return _rowcount(session.execute(stmt)) == 1


def complete_child(
    session: Session,
    *,
    child_id: uuid.UUID,
    parent_id: uuid.UUID,
    workspace_id: uuid.UUID,
    task_id: str,
    result_count: int,
) -> bool:
    """Mark a child completed, only if this task still owns it."""
    stmt = (
        update(ScrapeJobMetadata)
        .where(
            ScrapeJobMetadata.id == child_id,
            ScrapeJobMetadata.workspace_id == workspace_id,
            ScrapeJobMetadata.status == CHILD_RUNNING,
            ScrapeJobMetadata.celery_task_id == task_id,
        )
        .values(
            status=CHILD_COMPLETED,
            finished_at=_utcnow(),
            result_count=result_count,
            error_message=None,
            next_retry_at=None,
        )
    )
    if _rowcount(session.execute(stmt)) != 1:
        logger.info("bulk_child_completion_dropped", child_id=str(child_id))
        return False

    _bump_parent(
        session,
        parent_id=parent_id,
        workspace_id=workspace_id,
        running_delta=-1,
        completed_delta=1,
    )
    return True


def fail_child(
    session: Session,
    *,
    child: ClaimedQuery,
    task_id: str,
    error: str,
    limits: BulkLimits,
) -> str:
    """Record a child failure: requeue with backoff, or exhaust it.

    Returns 'requeued' | 'failed' | 'skipped'. 'skipped' means this worker no longer
    owns the row (it was reaped/restarted), so no counters are touched at all.
    """
    moment = _utcnow()
    decision = child_failure_decision(
        attempt=child.attempt, max_attempts=child.max_attempts
    )
    # Owner guard: only the task that still holds this child may change its state, so a
    # zombie worker whose claim was reaped cannot rewrite newer state (AC6).
    stmt = (
        update(ScrapeJobMetadata)
        .where(
            ScrapeJobMetadata.id == child.id,
            ScrapeJobMetadata.workspace_id == child.workspace_id,
            ScrapeJobMetadata.parent_id == child.parent_id,
            ScrapeJobMetadata.status == CHILD_RUNNING,
            ScrapeJobMetadata.celery_task_id == task_id,
        )
        .values(
            status=CHILD_QUEUED if decision == "requeued" else CHILD_FAILED,
            error_message=error[:2000],
            next_retry_at=(
                moment + timedelta(seconds=retry_delay_seconds(child.attempt, limits))
                if decision == "requeued"
                else None
            ),
            finished_at=None if decision == "requeued" else moment,
            started_at=None if decision == "requeued" else moment,
            celery_task_id=None if decision == "requeued" else task_id,
        )
    )
    if _rowcount(session.execute(stmt)) != 1:
        logger.info("bulk_child_failure_dropped", child_id=str(child.id))
        return "skipped"

    if decision == "requeued":
        _bump_parent(
            session,
            parent_id=child.parent_id,
            workspace_id=child.workspace_id,
            running_delta=-1,
            queued_delta=1,
        )
    else:
        _bump_parent(
            session,
            parent_id=child.parent_id,
            workspace_id=child.workspace_id,
            running_delta=-1,
            failed_delta=1,
        )
    return decision


def reap_stale_children(
    session: Session,
    *,
    parent_id: uuid.UUID,
    workspace_id: uuid.UUID,
    limits: BulkLimits,
    now: datetime | None = None,
) -> dict[str, int]:
    """Recover children abandoned by a crashed/recycled worker.

    Only rows still ``running`` past ``stale_claim_seconds`` are touched, and they are
    selected with ``SKIP LOCKED`` so a live worker is never disturbed. A recovered child
    returns to ``queued`` (retry) or ``failed`` (attempts exhausted); already-collected
    raw observations are left untouched, so recovery can never overwrite a newer
    successful result.
    """
    moment = now or _utcnow()
    cutoff = moment - timedelta(seconds=limits.stale_claim_seconds)

    candidates = (
        select(ScrapeJobMetadata.id)
        .where(
            ScrapeJobMetadata.parent_id == parent_id,
            ScrapeJobMetadata.workspace_id == workspace_id,
            ScrapeJobMetadata.status == CHILD_RUNNING,
            ScrapeJobMetadata.started_at.is_not(None),
            ScrapeJobMetadata.started_at < cutoff,
        )
        .limit(limits.query_batch_size)
        .with_for_update(skip_locked=True)
    )

    stmt = (
        update(ScrapeJobMetadata)
        .where(ScrapeJobMetadata.id.in_(candidates))
        .values(
            status=case(
                (ScrapeJobMetadata.attempts >= ScrapeJobMetadata.max_attempts, CHILD_FAILED),
                else_=CHILD_QUEUED,
            ),
            next_retry_at=moment + timedelta(seconds=retry_delay_seconds(1, limits)),
            started_at=None,
            finished_at=case(
                (ScrapeJobMetadata.attempts >= ScrapeJobMetadata.max_attempts, moment),
                else_=None,
            ),
            celery_task_id=None,
            error_message="recovered from stale claim",
        )
        .returning(ScrapeJobMetadata.id, ScrapeJobMetadata.status)
    )

    rows = session.execute(stmt).all()
    requeued = sum(1 for _cid, status in rows if status == CHILD_QUEUED)
    failed = sum(1 for _cid, status in rows if status == CHILD_FAILED)
    if requeued:
        _bump_parent(
            session,
            parent_id=parent_id,
            workspace_id=workspace_id,
            running_delta=-requeued,
            queued_delta=requeued,
        )
    if failed:
        _bump_parent(
            session,
            parent_id=parent_id,
            workspace_id=workspace_id,
            running_delta=-failed,
            failed_delta=failed,
        )
    if rows:
        logger.warning(
            "bulk_stale_claims_recovered",
            parent_id=str(parent_id),
            requeued=requeued,
            failed=failed,
        )
    return {"requeued": requeued, "failed": failed}


# --------------------------------------------------------------------------- #
# Counters
# --------------------------------------------------------------------------- #


def _bump_parent(
    session: Session,
    *,
    parent_id: uuid.UUID,
    workspace_id: uuid.UUID,
    queued_delta: int = 0,
    running_delta: int = 0,
    completed_delta: int = 0,
    failed_delta: int = 0,
    activate: bool = False,
) -> int:
    """Apply an atomic, expression-based counter delta to the parent row.

    Decrements are wrapped in ``GREATEST(col + delta, 0)`` so a racing transition can
    never drive a counter negative, and the parent can only move ``queued -> running``
    (never out of a terminal state) from here.
    """
    values: dict[str, Any] = {}
    for column, delta in (
        ("queued_count", queued_delta),
        ("running_count", running_delta),
        ("completed_count", completed_delta),
        ("failed_count", failed_delta),
    ):
        if delta == 0:
            continue
        target = getattr(BulkScrapeJob, column)
        values[column] = target + delta if delta > 0 else func.greatest(target + delta, 0)

    if activate:
        values["status"] = case(
            (BulkScrapeJob.status == "queued", "running"), else_=BulkScrapeJob.status
        )
        values["started_at"] = case(
            (BulkScrapeJob.started_at.is_(None), _utcnow()), else_=BulkScrapeJob.started_at
        )

    if not values:
        return 0

    stmt = update(BulkScrapeJob).where(
        BulkScrapeJob.id == parent_id,
        BulkScrapeJob.workspace_id == workspace_id,
    )
    if activate:
        stmt = stmt.where(BulkScrapeJob.status.in_(PARENT_ACTIVE_STATUSES))
    return _rowcount(session.execute(stmt.values(**values)))


def set_businesses_collected(
    session: Session,
    *,
    parent_id: uuid.UUID,
    workspace_id: uuid.UUID,
    count: int,
) -> None:
    """Store the distinct business count once the pipeline has linked observations."""
    session.execute(
        update(BulkScrapeJob)
        .where(
            BulkScrapeJob.id == parent_id,
            BulkScrapeJob.workspace_id == workspace_id,
        )
        .values(businesses_collected=max(0, count))
    )


def count_job_businesses(
    session: Session, *, parent_id: uuid.UUID, workspace_id: uuid.UUID
) -> int:
    """Distinct businesses produced by this job's children.

    Joins on ``raw_observations.source_job_id == str(child.id)``, which the bulk path
    sets explicitly, so the metric is per-job and workspace-scoped.
    """
    child_source_ids = (
        select(func.cast(ScrapeJobMetadata.id, String))
        .where(
            ScrapeJobMetadata.parent_id == parent_id,
            ScrapeJobMetadata.workspace_id == workspace_id,
        )
        .scalar_subquery()
    )
    result = session.execute(
        select(func.count(func.distinct(RawObservation.business_id))).where(
            RawObservation.workspace_id == workspace_id,
            RawObservation.business_id.is_not(None),
            RawObservation.source_job_id.in_(child_source_ids),
        )
    )
    return int(result.scalar() or 0)


# --------------------------------------------------------------------------- #
# Progress, finalization, resume
# --------------------------------------------------------------------------- #


def get_progress(
    session: Session, *, parent_id: uuid.UUID, workspace_id: uuid.UUID
) -> ParentProgress | None:
    """Read parent progress from a single row (no child aggregation)."""
    row = session.execute(
        select(BulkScrapeJob).where(
            BulkScrapeJob.id == parent_id,
            BulkScrapeJob.workspace_id == workspace_id,
        )
    ).scalar_one_or_none()
    if row is None:
        return None
    return ParentProgress(
        id=row.id,
        workspace_id=row.workspace_id,
        status=row.status,
        total_keywords=row.total_keywords,
        queued_count=row.queued_count,
        running_count=row.running_count,
        completed_count=row.completed_count,
        failed_count=row.failed_count,
        businesses_collected=row.businesses_collected,
        requests_planned=row.requests_planned,
        progress_percent=row.progress_percent,
    )


def finalize_parent(
    session: Session, *, parent_id: uuid.UUID, workspace_id: uuid.UUID
) -> str | None:
    """Latch the parent into a terminal status when no children remain in flight.

    Returns the new status only for the caller that won the latch, so post-completion
    side effects (the P10 pipeline) run exactly once even with duplicate delivery.
    """
    stmt = (
        update(BulkScrapeJob)
        .where(
            BulkScrapeJob.id == parent_id,
            BulkScrapeJob.workspace_id == workspace_id,
            BulkScrapeJob.status.in_(PARENT_ACTIVE_STATUSES),
            BulkScrapeJob.queued_count == 0,
            BulkScrapeJob.running_count == 0,
        )
        .values(
            status=case(
                (BulkScrapeJob.failed_count == 0, "completed"),
                (BulkScrapeJob.completed_count == 0, "failed"),
                else_="partial",
            ),
            finished_at=_utcnow(),
        )
        .returning(BulkScrapeJob.status)
    )
    won = session.execute(stmt).first()
    if won is None:
        return None
    status = str(won[0])
    logger.info("bulk_job_finalized", parent_id=str(parent_id), status=status)
    return status


def reopen_parent_for_resume(
    session: Session, *, parent_id: uuid.UUID, workspace_id: uuid.UUID
) -> None:
    """Move a terminal parent back to ``running`` so resumed work keeps flowing."""
    session.execute(
        update(BulkScrapeJob)
        .where(
            BulkScrapeJob.id == parent_id,
            BulkScrapeJob.workspace_id == workspace_id,
            BulkScrapeJob.status != "cancelled",
        )
        .values(status="running", finished_at=None)
    )


def retry_failed_children(
    session: Session,
    *,
    parent_id: uuid.UUID,
    workspace_id: uuid.UUID,
) -> int:
    """Requeue failed children only (requirement 10).

    Successful children are never selected, so their keywords are not re-scraped. The
    counter delta uses the statement's own rowcount, so it cannot drift.
    """
    stmt = (
        update(ScrapeJobMetadata)
        .where(
            ScrapeJobMetadata.parent_id == parent_id,
            ScrapeJobMetadata.workspace_id == workspace_id,
            ScrapeJobMetadata.status == CHILD_FAILED,
        )
        .values(
            status=CHILD_QUEUED,
            attempts=0,
            next_retry_at=None,
            error_message=None,
            started_at=None,
            finished_at=None,
            celery_task_id=None,
        )
    )
    requeued = _rowcount(session.execute(stmt))
    if requeued > 0:
        _bump_parent(
            session,
            parent_id=parent_id,
            workspace_id=workspace_id,
            queued_delta=requeued,
            failed_delta=-requeued,
        )
        reopen_parent_for_resume(
            session, parent_id=parent_id, workspace_id=workspace_id
        )
        logger.info("bulk_job_resume_queued", parent_id=str(parent_id), requeued=requeued)
    return requeued


def cancel_bulk_job(session: Session, *, parent_id: uuid.UUID, workspace_id: uuid.UUID) -> int:
    """Cancel outstanding work; in-flight children finish but are not re-dispatched."""
    stmt = (
        update(ScrapeJobMetadata)
        .where(
            ScrapeJobMetadata.parent_id == parent_id,
            ScrapeJobMetadata.workspace_id == workspace_id,
            ScrapeJobMetadata.status == CHILD_QUEUED,
        )
        .values(status=CHILD_CANCELLED, finished_at=_utcnow(), next_retry_at=None)
    )
    cancelled = _rowcount(session.execute(stmt))
    if cancelled:
        _bump_parent(
            session,
            parent_id=parent_id,
            workspace_id=workspace_id,
            queued_delta=-cancelled,
            completed_delta=cancelled,
        )
    session.execute(
        update(BulkScrapeJob)
        .where(
            BulkScrapeJob.id == parent_id,
            BulkScrapeJob.workspace_id == workspace_id,
        )
        .values(status="cancelled", finished_at=_utcnow())
    )
    return cancelled


def load_parent(
    session: Session, *, parent_id: uuid.UUID, workspace_id: uuid.UUID
) -> BulkScrapeJob | None:
    return session.execute(
        select(BulkScrapeJob).where(
            BulkScrapeJob.id == parent_id,
            BulkScrapeJob.workspace_id == workspace_id,
        )
    ).scalar_one_or_none()


def list_child_queries(
    session: Session,
    *,
    parent_id: uuid.UUID,
    workspace_id: uuid.UUID,
    status: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> Sequence[ScrapeJobMetadata]:
    """Page through children; never returns them all at once."""
    stmt = select(ScrapeJobMetadata).where(
        ScrapeJobMetadata.parent_id == parent_id,
        ScrapeJobMetadata.workspace_id == workspace_id,
    )
    if status:
        stmt = stmt.where(ScrapeJobMetadata.status == status)
    stmt = stmt.order_by(ScrapeJobMetadata.sort_order).limit(limit).offset(offset)
    return session.execute(stmt).scalars().all()


def has_queued_work(session: Session, *, parent_id: uuid.UUID, workspace_id: uuid.UUID) -> bool:
    row = session.execute(
        select(ScrapeJobMetadata.id)
        .where(
            ScrapeJobMetadata.parent_id == parent_id,
            ScrapeJobMetadata.workspace_id == workspace_id,
            ScrapeJobMetadata.status == CHILD_QUEUED,
        )
        .limit(1)
    ).first()
    return row is not None


def _rowcount(result: Any) -> int:
    count = getattr(result, "rowcount", None)
    return int(count) if isinstance(count, int) and count >= 0 else 0


__all__ = [
    "CHILD_CANCELLED",
    "CHILD_COMPLETED",
    "CHILD_FAILED",
    "CHILD_QUEUED",
    "CHILD_RUNNING",
    "ClaimedQuery",
    "ParentProgress",
    "cancel_bulk_job",
    "claim_child_queries",
    "child_failure_decision",
    "complete_child",
    "compute_capacity",
    "count_global_running",
    "count_job_businesses",
    "create_bulk_job",
    "decide_parent_status",
    "fail_child",
    "finalize_parent",
    "get_progress",
    "has_queued_work",
    "list_child_queries",
    "load_parent",
    "mark_child_started",
    "parent_lock_key",
    "reap_stale_children",
    "retry_failed_children",
    "set_businesses_collected",
    "try_acquire_parent_lock",
]
