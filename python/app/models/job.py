"""Queue-agnostic scrape job metadata sidecar (Celery + optional River coexistence)."""

from datetime import datetime

from sqlalchemy import BigInteger, DateTime, ForeignKey, Index, Integer, Text, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TenantMixin, UUIDPrimaryKeyMixin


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
