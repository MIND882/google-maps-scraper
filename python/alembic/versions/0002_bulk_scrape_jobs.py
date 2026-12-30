"""Bulk scrape jobs: parent aggregate table + child scheduling columns.

Revision ID: 0002_bulk_scrape_jobs
Revises: 0001_initial_schema
Create Date: 2026-12-30

P12 — agency-scale bulk keyword scraping.

STRICTLY ADDITIVE. Nothing is dropped, renamed or semantically altered:
  * new table ``bulk_scrape_jobs`` (parent job with denormalized progress counters)
  * nullable/defaulted columns on ``scrape_job_metadata`` so it can act as the
    per-keyword *child* row of a parent job
  * partial indexes used by the queue claim / progress / retry access paths

Existing rows are never touched: legacy single-keyword jobs keep
``parent_id IS NULL`` and continue to run through the unchanged code path.
The one addition to an existing table is a non-unique index on
``raw_observations (workspace_id, source_job_id)``; no data is rewritten.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0002_bulk_scrape_jobs"
down_revision: str | None = "0001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "bulk_scrape_jobs",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("api_key_id", sa.Integer(), nullable=True),
        sa.Column("name", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.Column("status", sa.Text(), server_default=sa.text("'queued'"), nullable=False),
        sa.Column("total_keywords", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("queued_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("running_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("completed_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("failed_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "businesses_collected", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("requests_planned", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column(
            "job_settings",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
        sa.DateTime(timezone=True),
        server_default=sa.text("now()"),
        nullable=False,
        ),
        sa.Column(
            "updated_at",
        sa.DateTime(timezone=True),
        server_default=sa.text("now()"),
        nullable=False,
        ),
        sa.ForeignKeyConstraint(["api_key_id"], ["api_keys.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint(
            "status IN ('queued','running','completed','partial','failed','cancelled')",
            name="ck_bulk_jobs_status",
        ),
        sa.CheckConstraint("total_keywords >= 0", name="ck_bulk_jobs_total_nonneg"),
        sa.CheckConstraint(
            "queued_count >= 0 AND running_count >= 0 "
            "AND completed_count >= 0 AND failed_count >= 0",
            name="ck_bulk_jobs_counters_nonneg",
        ),
        sa.CheckConstraint("businesses_collected >= 0", name="ck_bulk_jobs_collected_nonneg"),
    )
    op.create_index(
        "ix_bulk_jobs_workspace_created",
        "bulk_scrape_jobs",
        ["workspace_id", "created_at"],
    )
    op.create_index(
        "ix_bulk_jobs_active",
        "bulk_scrape_jobs",
        ["workspace_id", "status"],
        postgresql_where=sa.text("status IN ('queued','running')"),
    )

    # --- scrape_job_metadata becomes a schedulable child row ---
    op.add_column(
        "scrape_job_metadata",
        sa.Column("parent_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "scrape_job_metadata",
        sa.Column("sort_order", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )
    op.add_column(
        "scrape_job_metadata",
        sa.Column("attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )
    op.add_column(
        "scrape_job_metadata",
        sa.Column("max_attempts", sa.Integer(), server_default=sa.text("3"), nullable=False),
    )
    op.add_column(
        "scrape_job_metadata",
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column("scrape_job_metadata", sa.Column("error_message", sa.Text(), nullable=True))
    op.add_column(
        "scrape_job_metadata",
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "scrape_job_metadata",
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "scrape_job_metadata",
        sa.Column("requests_planned", sa.Integer(), server_default=sa.text("1"), nullable=False),
    )
    op.create_foreign_key(
        "fk_sjm_parent_bulk_job",
        "scrape_job_metadata",
        "bulk_scrape_jobs",
        ["parent_id"],
        ["id"],
        ondelete="CASCADE",
    )

    op.create_index("ix_sjm_parent_status", "scrape_job_metadata", ["parent_id", "status"])
    op.create_index(
        "ix_sjm_claimable",
        "scrape_job_metadata",
        ["parent_id", "sort_order"],
        postgresql_where=sa.text("parent_id IS NOT NULL AND status = 'queued'"),
    )
    op.create_index(
        "ix_sjm_retry_due",
        "scrape_job_metadata",
        ["next_retry_at"],
        postgresql_where=sa.text("status = 'queued' AND next_retry_at IS NOT NULL"),
    )
    op.create_index(
        "ix_sjm_running_started",
        "scrape_job_metadata",
        ["started_at"],
        postgresql_where=sa.text("status = 'running'"),
    )

    # Per-job provenance: "businesses collected" is counted per parent (requirement 8).
    op.create_index(
        "idx_observations_source_job",
        "raw_observations",
        ["workspace_id", "source_job_id"],
    )


def downgrade() -> None:
    op.drop_index("idx_observations_source_job", table_name="raw_observations")
    op.drop_index("ix_sjm_running_started", table_name="scrape_job_metadata")
    op.drop_index("ix_sjm_retry_due", table_name="scrape_job_metadata")
    op.drop_index("ix_sjm_claimable", table_name="scrape_job_metadata")
    op.drop_index("ix_sjm_parent_status", table_name="scrape_job_metadata")
    op.drop_constraint("fk_sjm_parent_bulk_job", "scrape_job_metadata", type_="foreignkey")

    op.drop_column("scrape_job_metadata", "requests_planned")
    op.drop_column("scrape_job_metadata", "finished_at")
    op.drop_column("scrape_job_metadata", "started_at")
    op.drop_column("scrape_job_metadata", "error_message")
    op.drop_column("scrape_job_metadata", "next_retry_at")
    op.drop_column("scrape_job_metadata", "max_attempts")
    op.drop_column("scrape_job_metadata", "attempts")
    op.drop_column("scrape_job_metadata", "sort_order")
    op.drop_column("scrape_job_metadata", "parent_id")

    op.drop_index("ix_bulk_jobs_active", table_name="bulk_scrape_jobs")
    op.drop_index("ix_bulk_jobs_workspace_created", table_name="bulk_scrape_jobs")
    op.drop_table("bulk_scrape_jobs")
