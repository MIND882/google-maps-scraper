"""Configurable industry profiles, rules, and business assignments."""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Double,
    ForeignKey,
    Index,
    Integer,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class IndustryProfile(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "industry_profiles"
    __table_args__ = (
        Index(
            "uq_profiles",
            text("COALESCE(workspace_id, '00000000-0000-0000-0000-000000000000'::uuid)"),
            "slug",
            "version",
            unique=True,
        ),
    )

    # NULL = global default profile shared across workspaces.
    workspace_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=True,
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    slug: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))

    rules: Mapped[list["IndustryProfileRule"]] = relationship(
        back_populates="profile", cascade="all, delete-orphan"
    )


class IndustryProfileRule(Base, UUIDPrimaryKeyMixin):
    __tablename__ = "industry_profile_rules"
    __table_args__ = (
        CheckConstraint(
            "rule_type IN ('required_field','category_match','keyword','scoring')",
            name="ck_industry_profile_rules_type",
        ),
        Index("idx_profile_rules", "profile_id", "sort_order"),
    )

    profile_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("industry_profiles.id", ondelete="CASCADE"),
        nullable=False,
    )
    rule_type: Mapped[str] = mapped_column(Text, nullable=False)
    field_name: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    operator: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'exists'"))
    value: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    weight: Mapped[float] = mapped_column(Double, nullable=False, server_default=text("0.0"))
    config: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))

    profile: Mapped["IndustryProfile"] = relationship(back_populates="rules")


class BusinessIndustryAssignment(Base):
    __tablename__ = "business_industry_assignments"
    __table_args__ = (
        CheckConstraint(
            "assigned_by IN ('auto','manual')",
            name="ck_business_industry_assignments_by",
        ),
    )

    business_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("businesses.id", ondelete="CASCADE"),
        primary_key=True,
    )
    profile_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("industry_profiles.id", ondelete="CASCADE"),
        primary_key=True,
    )
    confidence: Mapped[float] = mapped_column(Double, nullable=False, server_default=text("0.0"))
    assigned_by: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'auto'"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
