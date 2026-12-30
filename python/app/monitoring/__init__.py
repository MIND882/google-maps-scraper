"""Live scraping monitoring: durable events, derived progress, worker liveness (P13).

Split by concern so each piece is independently testable and so the API layer never
recomputes progress or hand-rolls an event row:

* :mod:`app.monitoring.events` — append-only event stream with an integer cursor (SSE-safe)
* :mod:`app.monitoring.progress` — percentages derived only from real completion counts
* :mod:`app.monitoring.heartbeat` — Celery worker liveness written from signals
"""

from app.monitoring.events import (
    add_event,
    emit_event,
    event_to_payload,
    latest_seq,
    read_events,
)
from app.monitoring.heartbeat import (
    DEFAULT_STALE_SECONDS,
    WorkerStatus,
    list_workers,
    register_signals,
    touch,
)
from app.monitoring.progress import (
    JobProgress,
    derive_child_progress,
    derive_parent_progress,
    derive_single_progress,
    load_progress,
    progress_from_counts,
)

__all__ = [
    "DEFAULT_STALE_SECONDS",
    "JobProgress",
    "WorkerStatus",
    "add_event",
    "derive_child_progress",
    "derive_parent_progress",
    "derive_single_progress",
    "emit_event",
    "event_to_payload",
    "latest_seq",
    "list_workers",
    "load_progress",
    "progress_from_counts",
    "read_events",
    "register_signals",
    "touch",
]
