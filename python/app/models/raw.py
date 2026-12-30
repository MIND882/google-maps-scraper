"""Immutable raw observations, ingestion errors, and retention policies."""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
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

from app.models.base import Base, TenantMixin, UUIDPrimaryKeyMixin


class RawObservation(Base, UUIDPrimaryKeyMixin, TenantMixin):
    __tablename__ = "raw_observations"
    __table_args__ = (
        CheckConstraint(
            "ingestion_status IN ('ingested','duplicate','failed')",
            name="ck_raw_observations_status",
        ),
        Index(
            "uq_observations_hash",
            "workspace_id",
            "payload_hash",
            unique=True,
        ),
        Index("idx_observations_business", "workspace_id", "business_id", "ingested_at"),
        # P12: per-job provenance lookups (businesses collected by a bulk parent).
        Index("idx_observations_source_job", "workspace_id", "source_job_id"),
        Index(
            "idx_observations_keys",
            "workspace_id",
            "place_id",
            postgresql_where=text("place_id IS NOT NULL"),
        ),
        Index(
            "idx_observations_data",
            "workspace_id",
            "data_id",
            postgresql_where=text("data_id IS NOT NULL"),
        ),
        Index(
            "idx_observations_cid",
            "workspace_id",
            "cid",
            postgresql_where=text("cid IS NOT NULL"),
        ),
        Index(
            "idx_observations_job",
            "scrape_job_id",
            postgresql_where=text("scrape_job_id IS NOT NULL"),
        ),
    )

    business_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("businesses.id", ondelete="SET NULL"),
        nullable=True,
    )
    # Logical reference to scrape job ID (no FK so raw observations survive job deletion).
    scrape_job_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    source: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'google_maps'")
    )
    source_job_id: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    search_query: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    place_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    data_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    cid: Mapped[str | None] = mapped_column(Text, nullable=True)
    link: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    payload_hash: Mapped[str] = mapped_column(Text, nullable=False)
    observed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    ingested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    ingestion_status: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'ingested'")
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)


class IngestionError(Base, UUIDPrimaryKeyMixin, TenantMixin):
    __tablename__ = "ingestion_errors"

    scrape_job_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    raw_payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    error_type: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'unknown'"))
    error_message: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class DataRetentionPolicy(Base):
    __tablename__ = "data_retention_policies"
    __table_args__ = (
        CheckConstraint(
            "data_type IN ('raw_observations','enrichment','verification','scores','jobs')",
            name="ck_retention_data_type",
        ),
        CheckConstraint(
            "action IN ('delete','anonymize','archive')",
            name="ck_retention_action",
        ),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        primary_key=True,
    )
    data_type: Mapped[str] = mapped_column(Text, primary_key=True)
    # NULL = retain indefinitely (default for raw_observations).
    retain_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    action: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'delete'"))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
