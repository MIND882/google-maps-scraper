"""Lead scoring pointer and append-only score history models."""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TenantMixin, UUIDPrimaryKeyMixin


class LeadScore(Base, UUIDPrimaryKeyMixin, TenantMixin):
    __tablename__ = "lead_scores"
    __table_args__ = (
        CheckConstraint("score >= 0 AND score <= 100", name="ck_lead_scores_range"),
        CheckConstraint("grade IN ('A','B','C','D')", name="ck_lead_scores_grade"),
        Index(
            "uq_scores_current",
            "business_id",
            "profile_id",
            unique=True,
            postgresql_where=text("is_current = true"),
        ),
        Index(
            "idx_scores_rank",
            "workspace_id",
            "score",
            postgresql_where=text("is_current = true"),
        ),
    )

    business_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("businesses.id", ondelete="CASCADE"),
        nullable=False,
    )
    profile_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("industry_profiles.id", ondelete="CASCADE"),
        nullable=False,
    )
    score: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False)
    grade: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'D'"))
    rule_version: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))
    factors: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    is_current: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    computed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class LeadScoreHistory(Base, UUIDPrimaryKeyMixin, TenantMixin):
    __tablename__ = "lead_score_history"
    __table_args__ = (
        CheckConstraint("score >= 0 AND score <= 100", name="ck_lead_score_history_range"),
        CheckConstraint("grade IN ('A','B','C','D')", name="ck_lead_score_history_grade"),
        Index("idx_score_history", "business_id", "computed_at"),
    )

    business_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("businesses.id", ondelete="CASCADE"),
        nullable=False,
    )
    profile_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("industry_profiles.id", ondelete="CASCADE"),
        nullable=False,
    )
    score: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False)
    grade: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'D'"))
    factors: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    rule_version: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))
    computed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
