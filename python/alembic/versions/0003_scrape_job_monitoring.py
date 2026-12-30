"""Scrape job events + worker heartbeats for live monitoring.

Revision ID: 0003_scrape_job_monitoring
Revises: 0002_bulk_scrape_jobs
Create Date: 2026-12-31

P13 — live scraping job monitoring.

STRICTLY ADDITIVE. Two new tables only; nothing is dropped, renamed, altered or rewritten,
and no existing table receives a new column or index:

  * ``scrape_job_events``       — append-only, timestamped activity stream
  * ``scrape_worker_heartbeats`` — Celery worker liveness written from signals

Design notes that matter to the migration itself:

  * ``seq`` is a ``BIGSERIAL`` primary key rather than a UUID because it doubles as the
    SSE cursor: a monotonic integer makes "resume after event N" exact and index-only, and
    lets the stream survive API restarts and page refreshes with no in-process state.
  * the partial unique index on ``(job_id, event_type, dedupe_key)`` backs
    ``INSERT ... ON CONFLICT DO NOTHING`` so Celery's at-least-once delivery cannot publish
    the same logical event twice.
  * ``created_at`` defaults to ``now()`` (database clock) so event ordering and worker
    staleness do not depend on any application process clock.

Downgrade removes exactly what upgrade created.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0003_scrape_job_monitoring"
down_revision: str | None = "0002_bulk_scrape_jobs"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "scrape_job_events",
        sa.Column("seq", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("job_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("parent_job_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column("level", sa.Text(), server_default=sa.text("'info'"), nullable=False),
        sa.Column("message", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.Column(
            "data",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("dedupe_key", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"], ["workspaces.id"], name="fk_sje_workspace", ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["scrape_job_metadata.id"],
            name="fk_sje_job",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["parent_job_id"],
            ["bulk_scrape_jobs.id"],
            name="fk_sje_parent",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("seq", name="pk_scrape_job_events"),
        sa.CheckConstraint("level IN ('info','warn','error')", name="ck_sje_level"),
    )
    op.create_index(
        "ix_events_job_seq", "scrape_job_events", ["job_id", "seq"], unique=False
    )
    op.create_index(
        "ix_events_parent_seq", "scrape_job_events", ["parent_job_id", "seq"], unique=False
    )
    op.create_index(
        "ix_events_workspace_created",
        "scrape_job_events",
        ["workspace_id", "created_at"],
        unique=False,
    )
    op.create_index(
        "uq_events_dedupe",
        "scrape_job_events",
        ["job_id", "event_type", "dedupe_key"],
        unique=True,
        postgresql_where=sa.text("dedupe_key IS NOT NULL"),
    )

    op.create_table(
        "scrape_worker_heartbeats",
        sa.Column("worker_id", sa.Text(), nullable=False),
        sa.Column("hostname", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.Column("pid", sa.Integer(), nullable=True),
        sa.Column("state", sa.Text(), server_default=sa.text("'running'"), nullable=False),
        sa.Column("pool", sa.Text(), nullable=True),
        sa.Column("concurrency", sa.Integer(), nullable=True),
        sa.Column("queue", sa.Text(), nullable=True),
        sa.Column(
            "tasks_started", sa.BigInteger(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "tasks_finished", sa.BigInteger(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("last_task_type", sa.Text(), nullable=True),
        sa.Column(
            "last_seen_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("worker_id", name="pk_scrape_worker_heartbeats"),
        sa.CheckConstraint(
            "state IN ('running','draining','stopped')", name="ck_swh_state"
        ),
    )
    op.create_index(
        "ix_worker_heartbeats_seen", "scrape_worker_heartbeats", ["last_seen_at"], unique=False
    )


def downgrade() -> None:
    # Drops exactly the objects created above, in reverse order. No other table is touched.
    op.drop_index("ix_worker_heartbeats_seen", table_name="scrape_worker_heartbeats")
    op.drop_table("scrape_worker_heartbeats")

    op.drop_index("uq_events_dedupe", table_name="scrape_job_events")
    op.drop_index("ix_events_workspace_created", table_name="scrape_job_events")
    op.drop_index("ix_events_parent_seq", table_name="scrape_job_events")
    op.drop_index("ix_events_job_seq", table_name="scrape_job_events")
    op.drop_table("scrape_job_events")
