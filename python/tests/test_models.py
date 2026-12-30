"""Metadata tests for SQLAlchemy 2.0 models (P1)."""

from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.models import Base

EXPECTED_TABLES = {
    "users",
    "workspaces",
    "workspace_members",
    "api_keys",
    "admin_sessions",
    "app_config",
    "rate_limits",
    "scrape_job_metadata",
    "bulk_scrape_jobs",
    "businesses",
    "business_identities",
    "business_merges",
    "raw_observations",
    "ingestion_errors",
    "data_retention_policies",
    "business_field_values",
    "enrichment_runs",
    "enrichment_records",
    "verification_events",
    "industry_profiles",
    "industry_profile_rules",
    "business_industry_assignments",
    "lead_scores",
    "lead_score_history",
}


def test_all_approved_tables_registered() -> None:
    assert EXPECTED_TABLES.issubset(Base.metadata.tables.keys())


def test_new_tables_use_uuid_primary_keys() -> None:
    uuid_pk_tables = [
        "workspaces",
        "scrape_job_metadata",
        "bulk_scrape_jobs",
        "businesses",
        "business_identities",
        "business_merges",
        "raw_observations",
        "ingestion_errors",
        "business_field_values",
        "enrichment_runs",
        "enrichment_records",
        "verification_events",
        "industry_profiles",
        "industry_profile_rules",
        "lead_scores",
        "lead_score_history",
    ]
    for table_name in uuid_pk_tables:
        table = Base.metadata.tables[table_name]
        pk_cols = list(table.primary_key.columns)
        assert len(pk_cols) == 1, f"{table_name} should have single PK column"
        assert isinstance(pk_cols[0].type, UUID), f"{table_name}.id must be UUID"


def test_raw_observations_payload_and_hash_index() -> None:
    table = Base.metadata.tables["raw_observations"]
    assert isinstance(table.c.raw_payload.type, JSONB)
    assert table.c.raw_payload.nullable is False
    assert table.c.scrape_job_id.foreign_keys == set()

    index_names = {idx.name for idx in table.indexes}
    assert "uq_observations_hash" in index_names


def test_partial_and_expression_indexes_present() -> None:
    businesses_idx = {idx.name for idx in Base.metadata.tables["businesses"].indexes}
    assert {"uq_businesses_place", "uq_businesses_data", "uq_businesses_cid"}.issubset(
        businesses_idx
    )

    field_idx = {idx.name for idx in Base.metadata.tables["business_field_values"].indexes}
    assert "uq_field_current" in field_idx

    score_idx = {idx.name for idx in Base.metadata.tables["lead_scores"].indexes}
    assert {"uq_scores_current", "idx_scores_rank"}.issubset(score_idx)

    profile_idx = {idx.name for idx in Base.metadata.tables["industry_profiles"].indexes}
    assert "uq_profiles" in profile_idx

    job_idx = {idx.name for idx in Base.metadata.tables["scrape_job_metadata"].indexes}
    assert {"uq_scrape_job_metadata_celery", "uq_scrape_job_metadata_river"}.issubset(job_idx)


def test_workspace_foreign_keys_on_tenant_tables() -> None:
    tenant_tables = [
        "scrape_job_metadata",
        "bulk_scrape_jobs",
        "businesses",
        "business_identities",
        "business_merges",
        "raw_observations",
        "ingestion_errors",
        "business_field_values",
        "enrichment_runs",
        "enrichment_records",
        "verification_events",
        "lead_scores",
        "lead_score_history",
    ]
    for table_name in tenant_tables:
        col = Base.metadata.tables[table_name].c.workspace_id
        assert col.nullable is False, f"{table_name}.workspace_id must be NOT NULL"
        targets = {fk.target_fullname for fk in col.foreign_keys}
        assert targets == {"workspaces.id"}
