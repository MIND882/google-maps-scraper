"""Parent job for agency-scale bulk keyword scraping (P12).

A ``BulkScrapeJob`` owns N child rows in ``scrape_job_metadata`` — one per validated
keyword. Progress is kept in denormalized counters so the dashboard can poll a
single row instead of aggregating thousands of children, and each counter is only
ever mutated with an atomic ``UPDATE ... SET x = x + 1`` in ``app.bulk.service``.
"""

from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TenantMixin, TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from app.models.job import ScrapeJobMetadata

BULK_JOB_STATUSES = ("queued", "running", "completed", "partial", "failed", "cancelled")
BULK_JOB_ACTIVE_STATUSES = ("queued", "running")


class BulkScrapeJob(Base, UUIDPrimaryKeyMixin, TenantMixin, TimestampMixin):
    """Aggregate parent of many single-keyword scrape jobs."""

    __tablename__ = "bulk_scrape_jobs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued','running','completed','partial','failed','cancelled')",
            name="ck_bulk_jobs_status",
        ),
        CheckConstraint("total_keywords >= 0", name="ck_bulk_jobs_total_nonneg"),
        CheckConstraint(
            "queued_count >= 0 AND running_count >= 0 "
            "AND completed_count >= 0 AND failed_count >= 0",
            name="ck_bulk_jobs_counters_nonneg",
        ),
        CheckConstraint("businesses_collected >= 0", name="ck_bulk_jobs_collected_nonneg"),
        Index("ix_bulk_jobs_workspace_created", "workspace_id", "created_at"),
        Index(
            "ix_bulk_jobs_active",
            "workspace_id",
            "status",
            postgresql_where=text("status IN ('queued','running')"),
        ),
    )

    api_key_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("api_keys.id", ondelete="SET NULL"), nullable=True
    )

    name: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    status: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'queued'")
    )

    # --- Requirement 8: parent-level progress, maintained atomically ---
    total_keywords: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    queued_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    running_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    completed_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    failed_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    businesses_collected: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )

    # Keywords x grid cells: the true request fan-out (requirement 12).
    requests_planned: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("1")
    )

    # Resolved limit/mode snapshot for this submission (lang, depth, fast_mode,
    # grid_bbox, concurrency, ...) so a job keeps behaving as configured even after
    # platform defaults change.
    job_settings: Mapped[dict[str, Any]] = mapped_column(
        JSONB(astext_type=Text()), nullable=False, server_default=text("'{}'::jsonb")
    )

    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # NOTE: children are deliberately NOT eager-loaded — a bulk job may own 5,000
    # rows. Reach for them through aggregate queries in app.bulk.service instead.
    children: Mapped[list["ScrapeJobMetadata"]] = relationship(
        back_populates="bulk_job",
        lazy="select",
        order_by="ScrapeJobMetadata.sort_order",
    )

    @property
    def processed_count(self) -> int:
        """Children that reached a terminal state (success or final failure)."""
        return self.completed_count + self.failed_count

    @property
    def progress_percent(self) -> float:
        if self.total_keywords <= 0:
            return 0.0
        return round(min(100.0, self.processed_count * 100.0 / self.total_keywords), 2)

    @property
    def is_terminal(self) -> bool:
        return self.status in ("completed", "partial", "failed", "cancelled")


__all__ = [
    "BULK_JOB_ACTIVE_STATUSES",
    "BULK_JOB_STATUSES",
    "BulkScrapeJob",
]
