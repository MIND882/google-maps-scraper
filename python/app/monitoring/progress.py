"""Progress derived from real completion counts (P13, requirement 8).

The rule this module exists to enforce: **never invent a percentage.** Progress comes only
from persisted counters that are updated by actual task/query completion
(``bulk_scrape_jobs`` counters maintained atomically in ``app.bulk.service``, and the child
row's own ``status``/``result_count``). Celery result states, broker queue lengths and
wall-clock estimates are deliberately not consulted — they do not mean "work finished".

When the total is unknown or a unit of work has no observable sub-progress, the result is
``mode="indeterminate"`` with ``percent=None`` and a machine-readable ``reason``. The UI
renders that as an animated bar rather than a fabricated number.
"""

from dataclasses import asdict, dataclass
from typing import Any

TERMINAL_PARENT_STATUSES = frozenset({"completed", "partial", "failed", "cancelled"})
TERMINAL_CHILD_STATUSES = frozenset({"completed", "failed", "cancelled", "skipped"})


@dataclass(frozen=True)
class JobProgress:
    """A progress snapshot safe to render directly."""

    kind: str  # "bulk" | "single"
    status: str
    total: int | None
    completed: int = 0
    failed: int = 0
    running: int = 0
    queued: int = 0
    collected: int = 0
    mode: str = "indeterminate"  # "determinate" | "indeterminate"
    percent: float | None = None
    reason: str = ""
    job_id: str | None = None
    parent_job_id: str | None = None
    requests_planned: int | None = None

    @property
    def terminal(self) -> bool:
        return self.status in TERMINAL_PARENT_STATUSES

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def clamp_percent(value: float) -> float:
    return round(max(0.0, min(100.0, value)), 1)


def determinate(completed: int, failed: int, total: int) -> tuple[float, int]:
    """Percentage and terminal count from completion numbers alone."""
    finished = max(0, completed) + max(0, failed)
    if total <= 0:
        raise ValueError("total must be positive for determinate progress")
    return clamp_percent(finished / total * 100.0), finished


def progress_from_counts(
    *,
    status: str,
    total: int | None,
    completed: int,
    failed: int,
    running: int,
    queued: int,
    collected: int,
    kind: str = "bulk",
    job_id: str | None = None,
    parent_job_id: str | None = None,
    requests_planned: int | None = None,
) -> JobProgress:
    """Pure derivation — the single place percentage arithmetic lives."""
    if total is not None and total > 0:
        percent, _finished = determinate(completed, failed, total)
        # A terminal parent always reports 100%: "done", not "successful". Status carries
        # the outcome (completed / partial / failed / cancelled).
        if status in TERMINAL_PARENT_STATUSES:
            percent = 100.0
        return JobProgress(
            kind=kind,
            status=status,
            total=total,
            completed=completed,
            failed=failed,
            running=running,
            queued=queued,
            collected=collected,
            mode="determinate",
            percent=percent,
            reason="" if status not in TERMINAL_PARENT_STATUSES else f"job {status}",
            job_id=job_id,
            parent_job_id=parent_job_id,
            requests_planned=requests_planned,
        )

    # No known total. A finished job still has a definite end state; anything in flight is
    # genuinely indeterminate and must not be rendered as a percentage.
    if status in TERMINAL_PARENT_STATUSES:
        return JobProgress(
            kind=kind,
            status=status,
            total=total,
            completed=completed,
            failed=failed,
            running=running,
            queued=queued,
            collected=collected,
            mode="determinate",
            percent=100.0,
            reason=f"job {status}",
            job_id=job_id,
            parent_job_id=parent_job_id,
            requests_planned=requests_planned,
        )

    reason = (
        "total unknown: keywords not registered yet"
        if kind == "bulk"
        else "single query has no observable sub-progress until it finishes"
    )
    return JobProgress(
        kind=kind,
        status=status,
        total=total,
        completed=completed,
        failed=failed,
        running=running,
        queued=queued,
        collected=collected,
        mode="indeterminate",
        percent=None,
        reason=reason,
        job_id=job_id,
        parent_job_id=parent_job_id,
        requests_planned=requests_planned,
    )


def derive_parent_progress(parent: Any) -> JobProgress:
    """From a ``BulkScrapeJob`` row (or duck-typed equivalent)."""
    return progress_from_counts(
        status=parent.status,
        total=int(parent.total_keywords),
        completed=int(parent.completed_count),
        failed=int(parent.failed_count),
        running=int(parent.running_count),
        queued=int(parent.queued_count),
        collected=int(parent.businesses_collected),
        kind="bulk",
        parent_job_id=str(parent.id),
    )


def derive_child_progress(child: Any) -> JobProgress:
    """Per-query progress inside a bulk job (a child is one keyword)."""
    total = int(child.requests_planned or 1)
    return progress_from_counts(
        status=child.status,
        total=total,
        completed=1 if child.status == "completed" else 0,
        failed=1 if child.status == "failed" else 0,
        running=1 if child.status == "running" else 0,
        queued=1 if child.status == "queued" else 0,
        collected=int(child.result_count or 0),
        kind="bulk",
        job_id=str(child.id),
        parent_job_id=str(child.parent_id) if child.parent_id else None,
        requests_planned=total,
    )


def derive_single_progress(job: Any) -> JobProgress:
    """Legacy single-keyword job: total is one, and sub-progress is unobservable."""
    terminal = job.status in TERMINAL_CHILD_STATUSES
    return progress_from_counts(
        status=job.status,
        # While running we report no usable total; this is what makes the bar indeterminate
        # instead of jumping 0% -> 100% with nothing in between.
        total=1 if terminal else None,
        completed=1 if job.status == "completed" else 0,
        failed=1 if job.status == "failed" else 0,
        running=1 if job.status == "running" else 0,
        queued=1 if job.status == "queued" else 0,
        collected=int(job.result_count or 0),
        kind="single",
        job_id=str(job.id),
        requests_planned=int(job.requests_planned or 1),
    )


def load_progress(
    session: Any, *, workspace_id: Any, job_id: Any = None, parent_id: Any = None
) -> JobProgress | None:
    """Read the counters that actually exist in the database and derive progress."""
    from app.models.bulk_job import BulkScrapeJob
    from app.models.job import ScrapeJobMetadata

    if parent_id is not None:
        parent = (
            session.query(BulkScrapeJob)
            .filter(BulkScrapeJob.id == parent_id, BulkScrapeJob.workspace_id == workspace_id)
            .one_or_none()
        )
        return derive_parent_progress(parent) if parent is not None else None

    if job_id is not None:
        child = (
            session.query(ScrapeJobMetadata)
            .filter(
                ScrapeJobMetadata.id == job_id,
                ScrapeJobMetadata.workspace_id == workspace_id,
            )
            .one_or_none()
        )
        if child is None:
            return None
        return (
            derive_child_progress(child)
            if getattr(child, "parent_id", None)
            else derive_single_progress(child)
        )
    return None


__all__ = [
    "JobProgress",
    "clamp_percent",
    "determinate",
    "derive_child_progress",
    "derive_parent_progress",
    "derive_single_progress",
    "load_progress",
    "progress_from_counts",
]
