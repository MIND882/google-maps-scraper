"""Queue-agnostic scrape job metadata sidecar (Celery + optional River coexistence).

Historically one row == one single-keyword scrape job. P12 keeps that meaning exactly
and reuses the same table as the *child* row of a bulk job: a child is still "one job
for one keyword", so the scraper, ingestion and pipeline code stay untouched. Legacy
rows simply have ``parent_id IS NULL`` and behave as they always did.
"""

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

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
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TenantMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from app.models.bulk_job import BulkScrapeJob

CHILD_STATUSES = ("queued", "running", "completed", "failed", "cancelled", "skipped")
CHILD_TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled", "skipped"})


class ScrapeJobMetadata(Base, UUIDPrimaryKeyMixin, TenantMixin):
    __tablename__ = "scrape_job_metadata"
    __table_args__ = (
        Index(
            "uq_scrape_job_metadata_celery",
            "celery_task_id",
            unique=True,
            postgresql_where=text("celery_task_id IS NOT NULL"),
        ),
        Index(
            "uq_scrape_job_metadata_river",
            "river_job_id",
            unique=True,
            postgresql_where=text("river_job_id IS NOT NULL"),
        ),
        Index("idx_scrape_job_metadata_workspace", "workspace_id", "created_at"),
        # --- Bulk scheduling (P12): claim, progress and retry access paths ---
        Index("ix_sjm_parent_status", "parent_id", "status"),
        Index(
            "ix_sjm_claimable",
            "parent_id",
            "sort_order",
            postgresql_where=text("parent_id IS NOT NULL AND status = 'queued'"),
        ),
        Index(
            "ix_sjm_retry_due",
            "next_retry_at",
            postgresql_where=text("status = 'queued' AND next_retry_at IS NOT NULL"),
        ),
        Index(
            "ix_sjm_running_started",
            "started_at",
            postgresql_where=text("status = 'running'"),
        ),
    )

    api_key_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("api_keys.id", ondelete="SET NULL"), nullable=True
    )
    celery_task_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Logical reference to legacy Go River job ID; intentionally NO FK constraint.
    river_job_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    keyword: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'queued'"))
    result_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    # --- Bulk child-query tracking (P12). All nullable/defaulted: legacy
    # single-keyword rows are untouched and keep parent_id IS NULL. ---
    parent_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("bulk_scrape_jobs.id", ondelete="CASCADE"), nullable=True
    )
    # Position in the submitted list, used for stable FIFO claiming.
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    # Attempt bookkeeping for requirement 10 (resume failed keywords only).
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("3"))
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Grid cells requested for this keyword (1 when grid mode is off).
    requests_planned: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("1")
    )

    bulk_job: Mapped["BulkScrapeJob | None"] = relationship(
        back_populates="children",
        lazy="select",
    )

    @property
    def is_terminal(self) -> bool:
        return self.status in CHILD_TERMINAL_STATUSES
