"""Schema tests for bulk scrape jobs (P12) — additive-only guarantees.

These assert the safety properties the correction demanded: existing
single-keyword jobs are untouched, every new column is nullable or defaulted, and
the parent/child relationship plus the queue access-path indexes exist.
"""

from sqlalchemy import CheckConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import configure_mappers

from app.models import Base, BulkScrapeJob, ScrapeJobMetadata

NEW_CHILD_COLUMNS = (
    "parent_id",
    "sort_order",
    "attempts",
    "max_attempts",
    "next_retry_at",
    "error_message",
    "started_at",
    "finished_at",
    "requests_planned",
)


def _checks(table_name: str) -> set[str]:
    table = Base.metadata.tables[table_name]
    return {
        constraint.name
        for constraint in table.constraints
        if isinstance(constraint, CheckConstraint) and constraint.name
    }


def test_parent_table_registered_with_uuid_pk_and_workspace_fk() -> None:
    table = Base.metadata.tables["bulk_scrape_jobs"]
    pk = list(table.primary_key.columns)
    assert len(pk) == 1 and pk[0].name == "id"

    workspace = table.c.workspace_id
    assert workspace.nullable is False
    assert {fk.target_fullname for fk in workspace.foreign_keys} == {"workspaces.id"}
    assert {fk.ondelete for fk in workspace.foreign_keys} == {"CASCADE"}


def test_parent_has_all_progress_columns_for_requirement_8() -> None:
    table = Base.metadata.tables["bulk_scrape_jobs"]
    for column in (
        "total_keywords",
        "queued_count",
        "running_count",
        "completed_count",
        "failed_count",
        "businesses_collected",
    ):
        assert column in table.columns, f"missing progress column {column}"
        assert table.c[column].nullable is False
        assert str(table.c[column].server_default.arg) == "0"


def test_parent_status_is_constrained_and_defaults_to_queued() -> None:
    table = Base.metadata.tables["bulk_scrape_jobs"]
    assert str(table.c.status.server_default.arg) == "'queued'"
    assert "ck_bulk_jobs_status" in _checks("bulk_scrape_jobs")
    assert "ck_bulk_jobs_counters_nonneg" in _checks("bulk_scrape_jobs")


def test_parent_settings_snapshot_is_jsonb() -> None:
    table = Base.metadata.tables["bulk_scrape_jobs"]
    assert isinstance(table.c.job_settings.type, JSONB)
    assert table.c.job_settings.nullable is False


def test_child_columns_are_added_and_safe_for_legacy_rows() -> None:
    table = Base.metadata.tables["scrape_job_metadata"]
    for column in NEW_CHILD_COLUMNS:
        assert column in table.columns, f"missing child column {column}"
        col = table.c[column]
        # Every new column must be nullable or carry a server default so existing
        # rows (and the existing single-keyword INSERT path) keep working.
        assert col.nullable or col.server_default is not None, (
            f"{column} must be nullable or defaulted"
        )


def test_child_parent_fk_cascades_with_named_constraint() -> None:
    col = Base.metadata.tables["scrape_job_metadata"].c.parent_id
    assert col.nullable is True
    assert {fk.target_fullname for fk in col.foreign_keys} == {"bulk_scrape_jobs.id"}
    assert {fk.ondelete for fk in col.foreign_keys} == {"CASCADE"}


def test_provenance_index_added_for_business_counting() -> None:
    """count_job_businesses needs (workspace_id, source_job_id) to stay cheap."""
    obs_indexes = {idx.name for idx in Base.metadata.tables["raw_observations"].indexes}
    assert "idx_observations_source_job" in obs_indexes
    # The immutability guarantees from P2 must be untouched by P12.
    assert "uq_observations_hash" in obs_indexes


def test_queue_access_path_indexes_exist() -> None:
    job_indexes = {idx.name for idx in Base.metadata.tables["scrape_job_metadata"].indexes}
    assert {"ix_sjm_parent_status", "ix_sjm_claimable", "ix_sjm_retry_due",
            "ix_sjm_running_started"}.issubset(job_indexes)

    bulk_indexes = {idx.name for idx in Base.metadata.tables["bulk_scrape_jobs"].indexes}
    assert {"ix_bulk_jobs_workspace_created", "ix_bulk_jobs_active"}.issubset(bulk_indexes)


def test_claim_index_is_partial_on_queued_children() -> None:
    indexes = {
        idx.name: idx for idx in Base.metadata.tables["scrape_job_metadata"].indexes
    }
    claim = indexes["ix_sjm_claimable"]
    where = str(claim.dialect_options["postgresql"]["where"])
    assert "parent_id IS NOT NULL" in where and "status = 'queued'" in where


def test_legacy_unique_indexes_are_preserved() -> None:
    indexes = {idx.name for idx in Base.metadata.tables["scrape_job_metadata"].indexes}
    assert {"uq_scrape_job_metadata_celery", "uq_scrape_job_metadata_river"}.issubset(indexes)


def test_relationships_resolve_in_both_directions() -> None:
    configure_mappers()
    assert BulkScrapeJob.__mapper__.relationships["children"].direction.name == "ONETOMANY"
    assert ScrapeJobMetadata.__mapper__.relationships["bulk_job"].uselist is False


def test_children_are_not_eager_loaded() -> None:
    configure_mappers()
    # A parent may own 5,000 children: implicit loading would be catastrophic.
    assert BulkScrapeJob.__mapper__.relationships["children"].lazy == "select"


def test_parent_progress_math() -> None:
    job = BulkScrapeJob(
        workspace_id="00000000-0000-0000-0000-000000000000",
        total_keywords=1_000,
        completed_count=600,
        failed_count=25,
        running_count=2,
        queued_count=373,
        status="running",
    )
    assert job.processed_count == 625
    assert job.progress_percent == 62.5
    assert job.is_terminal is False


def test_child_terminal_state_helper() -> None:
    assert ScrapeJobMetadata(status="completed", workspace_id="x").is_terminal is True
    assert ScrapeJobMetadata(status="running", workspace_id="x").is_terminal is False


def test_existing_single_keyword_job_shape_still_valid() -> None:
    # The P11/P8 contract: keyword, status, result_count must remain untouched.
    table = Base.metadata.tables["scrape_job_metadata"]
    assert table.c.keyword.nullable is False
    assert str(table.c.status.server_default.arg) == "'queued'"
    assert str(table.c.result_count.server_default.arg) == "0"
