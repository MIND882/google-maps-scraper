"""Business master, identity resolution, merge audit, and field provenance models."""

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Double,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TenantMixin, TimestampMixin, UUIDPrimaryKeyMixin


class Business(Base, UUIDPrimaryKeyMixin, TenantMixin, TimestampMixin):
    __tablename__ = "businesses"
    __table_args__ = (
        CheckConstraint(
            "status IN ('active','merged','archived')",
            name="ck_businesses_status",
        ),
        Index(
            "uq_businesses_place",
            "workspace_id",
            "place_id",
            unique=True,
            postgresql_where=text("place_id IS NOT NULL AND deleted_at IS NULL"),
        ),
        Index(
            "uq_businesses_data",
            "workspace_id",
            "data_id",
            unique=True,
            postgresql_where=text("data_id IS NOT NULL AND deleted_at IS NULL"),
        ),
        Index(
            "uq_businesses_cid",
            "workspace_id",
            "cid",
            unique=True,
            postgresql_where=text("cid IS NOT NULL AND deleted_at IS NULL"),
        ),
        Index("idx_businesses_name", "workspace_id", "normalized_name"),
        Index(
            "idx_businesses_geo",
            "workspace_id",
            "city",
            "primary_category",
            postgresql_where=text("deleted_at IS NULL"),
        ),
        Index(
            "idx_businesses_active",
            "workspace_id",
            "status",
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    canonical_name: Mapped[str] = mapped_column(Text, nullable=False)
    normalized_name: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    primary_category: Mapped[str | None] = mapped_column(Text, nullable=True)
    categories: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default=text("'{}'::text[]")
    )
    status: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'active'")
    )
    street: Mapped[str | None] = mapped_column(Text, nullable=True)
    city: Mapped[str | None] = mapped_column(Text, nullable=True)
    state: Mapped[str | None] = mapped_column(Text, nullable=True)
    postal_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    country: Mapped[str | None] = mapped_column(Text, nullable=True)
    latitude: Mapped[float | None] = mapped_column(Double, nullable=True)
    longitude: Mapped[float | None] = mapped_column(Double, nullable=True)
    phone_normalized: Mapped[str | None] = mapped_column(Text, nullable=True)
    website_normalized: Mapped[str | None] = mapped_column(Text, nullable=True)
    place_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    data_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    cid: Mapped[str | None] = mapped_column(Text, nullable=True)
    plus_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    review_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    review_rating: Mapped[float | None] = mapped_column(Double, nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    observation_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    identities: Mapped[list["BusinessIdentity"]] = relationship(
        back_populates="business", cascade="all, delete-orphan"
    )
    field_values: Mapped[list["BusinessFieldValue"]] = relationship(
        back_populates="business", cascade="all, delete-orphan"
    )


class BusinessIdentity(Base, UUIDPrimaryKeyMixin, TenantMixin):
    __tablename__ = "business_identities"
    __table_args__ = (
        CheckConstraint(
            "identity_type IN ("
            "'place_id','data_id','cid','link','plus_code','phone_name','geo_name')",
            name="ck_business_identities_type",
        ),
        UniqueConstraint(
            "workspace_id",
            "identity_type",
            "identity_value",
            name="uq_business_identities_lookup",
        ),
    )

    business_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("businesses.id", ondelete="CASCADE"),
        nullable=False,
    )
    identity_type: Mapped[str] = mapped_column(Text, nullable=False)
    identity_value: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'google_maps'")
    )
    is_primary: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    confidence: Mapped[float] = mapped_column(Double, nullable=False, server_default=text("1.0"))
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    observation_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )

    business: Mapped["Business"] = relationship(back_populates="identities")


class BusinessMerge(Base, UUIDPrimaryKeyMixin, TenantMixin):
    __tablename__ = "business_merges"

    survivor_business_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("businesses.id", ondelete="CASCADE"),
        nullable=False,
    )
    merged_business_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("businesses.id", ondelete="CASCADE"),
        nullable=False,
    )
    reason: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    merged_by: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'system'"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class BusinessFieldValue(Base, UUIDPrimaryKeyMixin, TenantMixin):
    __tablename__ = "business_field_values"
    __table_args__ = (
        CheckConstraint(
            "source_type IN ('raw_observation','enrichment','manual')",
            name="ck_business_field_values_source_type",
        ),
        Index(
            "uq_field_current",
            "business_id",
            "field_name",
            unique=True,
            postgresql_where=text("is_current = true"),
        ),
        Index("idx_field_values", "business_id", "field_name", "created_at"),
    )

    business_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("businesses.id", ondelete="CASCADE"),
        nullable=False,
    )
    field_name: Mapped[str] = mapped_column(Text, nullable=False)
    field_value: Mapped[str] = mapped_column(Text, nullable=False)
    normalized_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_type: Mapped[str] = mapped_column(Text, nullable=False)
    source_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    confidence: Mapped[float] = mapped_column(Double, nullable=False, server_default=text("1.0"))
    is_current: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    business: Mapped["Business"] = relationship(back_populates="field_values")
