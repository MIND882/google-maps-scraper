"""Pure limit resolution and workload math for bulk scrape jobs.

Nothing in this module touches the database or the queue: it resolves the
configured ceiling (settings -> optional workspace overrides, always clamped to the
platform hard cap) and computes the true request fan-out of a submission so that
grid mode is accounted for *before* any work is scheduled.

``BulkLimits.from_settings`` keeps the invariants the dispatcher relies on:

* ``workspace_concurrency <= global_concurrency``
* ``stale_claim_seconds > child_timeout_seconds``
* ``max_keywords <= hard_max_keywords``
"""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from app.bulk.keywords import BulkKeywordError, KeywordLimits
from app.core.config import Settings
from app.scraping.grid import BoundingBox, estimate_cell_count

# Overrides that must never exceed the platform hard ceiling.
_CLAMPED_KEYS = frozenset(
    {
        "max_keywords",
        "max_keyword_length",
        "max_lines",
        "max_requests_per_job",
        "workspace_concurrency",
        "global_concurrency",
        "keywords_per_hour_per_workspace",
    }
)

# Safety rails applied to *any* override value, regardless of configuration.
_ABSOLUTE_MAX: dict[str, int] = {
    "query_batch_size": 500,
    "workspace_concurrency": 64,
    "global_concurrency": 256,
    "max_attempts": 10,
    "dispatch_countdown_seconds": 3600,
    "child_timeout_seconds": 3600,
    "stale_claim_seconds": 86_400,
    "retry_backoff_seconds": 3600,
}


class BulkWorkloadError(ValueError):
    """Raised when a submission's total request fan-out exceeds the configured cap."""

    def __init__(self, message: str, *, planned_requests: int = 0, limit: int = 0) -> None:
        super().__init__(message)
        self.message = message
        self.planned_requests = planned_requests
        self.limit = limit

    def to_dict(self) -> dict[str, object]:
        return {
            "detail": self.message,
            "planned_requests": self.planned_requests,
            "limit": self.limit,
        }


@dataclass(frozen=True, slots=True)
class BulkLimits:
    """Effective limits for one bulk job, fully resolved and clamped."""

    max_keywords: int
    hard_max_keywords: int
    max_keyword_length: int
    max_lines: int
    max_requests_per_job: int
    query_batch_size: int
    workspace_concurrency: int
    global_concurrency: int
    max_active_jobs_per_workspace: int
    dispatch_countdown_seconds: int
    child_timeout_seconds: int
    stale_claim_seconds: int
    max_attempts: int
    retry_backoff_seconds: int
    keywords_per_hour_per_workspace: int
    pipeline_batch_size: int
    pipeline_max_passes: int
    source: str = "settings"

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        overrides: Mapping[str, Any] | None = None,
    ) -> "BulkLimits":
        """Build limits from settings, applying optional overrides with hard clamps."""
        limits = cls(
            max_keywords=settings.bulk_max_keywords_per_job,
            hard_max_keywords=settings.bulk_hard_max_keywords_per_job,
            max_keyword_length=settings.bulk_max_keyword_length,
            max_lines=settings.bulk_max_upload_lines,
            max_requests_per_job=settings.bulk_max_requests_per_job,
            query_batch_size=settings.bulk_query_batch_size,
            workspace_concurrency=settings.bulk_workspace_concurrency,
            global_concurrency=settings.bulk_global_concurrency,
            max_active_jobs_per_workspace=settings.bulk_max_active_jobs_per_workspace,
            dispatch_countdown_seconds=settings.bulk_dispatch_countdown_seconds,
            child_timeout_seconds=settings.bulk_child_timeout_seconds,
            stale_claim_seconds=settings.bulk_stale_claim_seconds,
            max_attempts=settings.bulk_max_attempts,
            retry_backoff_seconds=settings.bulk_retry_backoff_seconds,
            keywords_per_hour_per_workspace=settings.bulk_keywords_per_hour_per_workspace,
            pipeline_batch_size=settings.bulk_pipeline_batch_size,
            pipeline_max_passes=settings.bulk_pipeline_max_passes,
        )
        if not overrides:
            return limits
        return limits.with_overrides(overrides)

    def with_overrides(self, overrides: Mapping[str, Any]) -> "BulkLimits":
        """Return limits with per-workspace overrides applied and invariants restored."""
        current = {f: getattr(self, f) for f in self.__dataclass_fields__}
        applied: dict[str, int] = {}
        for key, raw in overrides.items():
            if key not in current or key in ("hard_max_keywords", "source"):
                continue  # unknown or non-overridable keys are ignored
            try:
                value = int(raw)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                continue
            if value < 1:
                continue
            if key in _ABSOLUTE_MAX:
                value = min(value, _ABSOLUTE_MAX[key])
            applied[key] = value

        if not applied:
            return self

        # Keyword ceiling is always bounded by the platform hard maximum.
        if "max_keywords" in applied:
            applied["max_keywords"] = min(applied["max_keywords"], self.hard_max_keywords)
        applied["global_concurrency"] = min(
            applied.get("global_concurrency", self.global_concurrency),
            _ABSOLUTE_MAX["global_concurrency"],
        )
        # A workspace can never be allowed more parallelism than the platform.
        applied["workspace_concurrency"] = min(
            applied.get("workspace_concurrency", self.workspace_concurrency),
            applied["global_concurrency"],
        )
        # Stale-claim detection must outlive the soft timeout it is meant to catch.
        applied["stale_claim_seconds"] = max(
            applied.get("stale_claim_seconds", self.stale_claim_seconds),
            applied.get("child_timeout_seconds", self.child_timeout_seconds) + 30,
        )
        return replace(self, **applied, source="override")

    @property
    def keyword_limits(self) -> KeywordLimits:
        """Parsing-level limits understood by :mod:`app.bulk.keywords`."""
        return KeywordLimits(
            max_keywords=self.max_keywords,
            max_keyword_length=self.max_keyword_length,
            max_lines=self.max_lines,
        )

    def to_dict(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in self.__dataclass_fields__}


@dataclass(frozen=True, slots=True)
class WorkloadEstimate:
    """How much real work a submission implies."""

    keywords: int
    cells_per_keyword: int
    planned_requests: int

    def to_dict(self) -> dict[str, int]:
        return {
            "keywords": self.keywords,
            "cells_per_keyword": self.cells_per_keyword,
            "planned_requests": self.planned_requests,
        }


def resolve_cell_count(grid_bbox: str | None, grid_cell_km: float) -> int:
    """Number of grid cells per keyword (1 when grid mode is off).

    Raises ``ValueError`` for a malformed bounding box, which callers surface as a
    422 rather than silently falling back to non-grid scraping.
    """
    if not grid_bbox or not grid_bbox.strip():
        return 1
    bbox = BoundingBox.parse(grid_bbox)
    return max(1, estimate_cell_count(bbox, grid_cell_km))


def estimate_workload(
    keyword_count: int,
    *,
    grid_bbox: str | None = None,
    grid_cell_km: float = 1.0,
) -> WorkloadEstimate:
    """Combine the keyword count with grid fan-out into a real request count."""
    cells = resolve_cell_count(grid_bbox, grid_cell_km)
    return WorkloadEstimate(
        keywords=keyword_count,
        cells_per_keyword=cells,
        planned_requests=keyword_count * cells,
    )


def enforce_keyword_budget(count: int, limits: BulkLimits) -> None:
    """Raise a typed, machine-readable error when the keyword ceiling is exceeded."""
    if count > limits.max_keywords:
        raise BulkKeywordError(
            f"too many keywords: {count} submitted, {limits.max_keywords} allowed "
            f"for this workspace (platform maximum {limits.hard_max_keywords})",
            accepted=count,
            limit=limits.max_keywords,
        )


def enforce_workload(estimate: WorkloadEstimate, limits: BulkLimits) -> None:
    """Raise when keywords x grid cells would exceed the per-job request cap."""
    if estimate.planned_requests > limits.max_requests_per_job:
        raise BulkWorkloadError(
            f"workload too large: {estimate.keywords} keywords x "
            f"{estimate.cells_per_keyword} grid cells = {estimate.planned_requests} "
            f"requests, limit is {limits.max_requests_per_job}",
            planned_requests=estimate.planned_requests,
            limit=limits.max_requests_per_job,
        )


def retry_delay_seconds(attempt: int, limits: BulkLimits) -> int:
    """Exponential backoff for a child query retry (attempt is 1-based)."""
    exponent = max(0, attempt - 1)
    # Bit shift rather than ``2 ** exponent``: typeshed widens int ** int to Any.
    delay = limits.retry_backoff_seconds * (1 << exponent)
    cap: int = _ABSOLUTE_MAX["retry_backoff_seconds"]
    return min(delay, cap)
