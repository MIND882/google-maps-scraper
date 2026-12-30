"""Durable monitoring models for live scraping observation (P13).

Two append-only tables, deliberately independent of the scrape pipeline's own
transaction lifecycle:

* ``ScrapeJobEvent`` — the timestamped activity stream. Its primary key is a plain
  ``BIGSERIAL`` (``seq``) rather than a UUID because it doubles as the SSE cursor: a
  monotonic integer gives "give me everything after event N" semantics that survive an API
  restart, a page refresh and a reconnect, with no in-process state anywhere.
* ``ScrapeWorkerHeartbeat`` — worker liveness written from Celery signals. There is no
  ``beat_schedule`` in this project and workers recycle every
  ``worker_max_tasks_per_child`` tasks, so a periodic task or an in-memory registry would
  both be wrong; staleness is computed from the *database* clock instead.

Both are additive: nothing existing changes meaning.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

EVENT_LEVELS = ("info", "warn", "error")

# The vocabulary of the activity stream. Kept as constants so the emitters, the API and the
# UI cannot drift apart silently.
EVENT_JOB_CREATED = "job_created"
EVENT_TASK_RECEIVED = "task_received"
EVENT_DISPATCH_BATCH = "dispatch_batch"
EVENT_REQUEST_STARTED = "request_started"
EVENT_REQUEST_COMPLETED = "request_completed"
EVENT_OBSERVATIONS_SAVED = "observations_saved"
EVENT_BUSINESSES_COLLECTED = "businesses_collected"
EVENT_QUERY_REQUEUED = "query_requeued"
EVENT_QUERY_FAILED = "query_failed"
EVENT_JOB_COMPLETED = "job_completed"
EVENT_JOB_FAILED = "job_failed"
EVENT_PIPELINE_PASS = "pipeline_pass"

# --- Go scraping engine (P15) -----------------------------------------------------------
# One durable record per engine run: which binary, how long, how many businesses, and the
# reason it stopped (ok / rate_limited / timeout / cancelled / crashed / fallback). The
# dashboard reads this to answer "is the Go engine actually running?".
EVENT_ENGINE_REPORTED = "engine_reported"

ALL_EVENT_TYPES = (
    EVENT_JOB_CREATED,
    EVENT_TASK_RECEIVED,
    EVENT_DISPATCH_BATCH,
    EVENT_REQUEST_STARTED,
    EVENT_REQUEST_COMPLETED,
    EVENT_OBSERVATIONS_SAVED,
    EVENT_BUSINESSES_COLLECTED,
    EVENT_QUERY_REQUEUED,
    EVENT_QUERY_FAILED,
    EVENT_JOB_COMPLETED,
    EVENT_JOB_FAILED,
    EVENT_PIPELINE_PASS,
    EVENT_ENGINE_REPORTED,
)

WORKER_STATE_RUNNING = "running"
WORKER_STATE_DRAINING = "draining"
WORKER_STATE_STOPPED = "stopped"


class ScrapeJobEvent(Base):
    """One timestamped entry in a job's live activity stream."""

    __tablename__ = "scrape_job_events"
    __table_args__ = (
        # Stream reads: "events for this job after cursor seq".
        Index("ix_events_job_seq", "job_id", "seq"),
        Index("ix_events_parent_seq", "parent_job_id", "seq"),
        # History views and retention sweeps.
        Index("ix_events_workspace_created", "workspace_id", "created_at"),
        # Idempotency under Celery's at-least-once delivery: a duplicate task delivery
        # must not publish the same logical event twice.
        Index(
            "uq_events_dedupe",
            "job_id",
            "event_type",
            "dedupe_key",
            unique=True,
            postgresql_where=text("dedupe_key IS NOT NULL"),
        ),
    )

    # Monotonic across all workers: single sequence, used as the SSE cursor.
    seq: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    # Both nullable: a bulk parent has no single job row, and an event may be emitted
    # before the job row is committed.
    job_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("scrape_job_metadata.id", ondelete="CASCADE"),
        nullable=True,
    )
    parent_job_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("bulk_scrape_jobs.id", ondelete="CASCADE"),
        nullable=True,
    )

    event_type: Mapped[str] = mapped_column(Text, nullable=False)
    level: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'info'"))
    message: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    data: Mapped[dict[str, Any]] = mapped_column(
        JSONB(astext_type=Text()), nullable=False, server_default=text("'{}'::jsonb")
    )
    dedupe_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class ScrapeWorkerHeartbeat(Base):
    """Liveness and throughput of one Celery worker process."""

    __tablename__ = "scrape_worker_heartbeats"
    __table_args__ = (Index("ix_worker_heartbeats_seen", "last_seen_at"),)

    # ``celery@hostname`` — stable across a process recycle, so a worker that restarts
    # updates its own row instead of accumulating ghosts.
    worker_id: Mapped[str] = mapped_column(Text, primary_key=True)
    hostname: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    pid: Mapped[int | None] = mapped_column(Integer, nullable=True)
    state: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'running'")
    )
    pool: Mapped[str | None] = mapped_column(Text, nullable=True)
    concurrency: Mapped[int | None] = mapped_column(Integer, nullable=True)
    queue: Mapped[str | None] = mapped_column(Text, nullable=True)

    tasks_started: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text("0")
    )
    tasks_finished: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text("0")
    )
    last_task_type: Mapped[str | None] = mapped_column(Text, nullable=True)

    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


__all__ = [
    "ALL_EVENT_TYPES",
    "EVENT_BUSINESSES_COLLECTED",
    "EVENT_DISPATCH_BATCH",
    "EVENT_ENGINE_REPORTED",
    "EVENT_JOB_COMPLETED",
    "EVENT_JOB_CREATED",
    "EVENT_JOB_FAILED",
    "EVENT_OBSERVATIONS_SAVED",
    "EVENT_PIPELINE_PASS",
    "EVENT_QUERY_FAILED",
    "EVENT_QUERY_REQUEUED",
    "EVENT_REQUEST_COMPLETED",
    "EVENT_REQUEST_STARTED",
    "EVENT_TASK_RECEIVED",
    "ScrapeJobEvent",
    "ScrapeWorkerHeartbeat",
    "WORKER_STATE_DRAINING",
    "WORKER_STATE_RUNNING",
    "WORKER_STATE_STOPPED",
]
