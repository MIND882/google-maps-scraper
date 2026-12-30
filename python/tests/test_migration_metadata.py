"""Offline migration SQL verification for Alembic 0001 + 0002 (P1, P12)."""

from pathlib import Path

from alembic.config import Config

from alembic import command

PYTHON_ROOT = Path(__file__).resolve().parents[1]


def test_alembic_offline_upgrade_sql_contains_core_objects(capsys) -> None:
    cfg = Config(str(PYTHON_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PYTHON_ROOT / "alembic"))

    command.upgrade(cfg, "head", sql=True)
    sql = capsys.readouterr().out

    assert "CREATE EXTENSION IF NOT EXISTS pgcrypto" in sql
    assert "CREATE TABLE workspaces" in sql
    assert "CREATE TABLE businesses" in sql
    assert "CREATE TABLE raw_observations" in sql
    assert "CREATE UNIQUE INDEX uq_observations_hash" in sql
    assert "CREATE UNIQUE INDEX uq_field_current" in sql
    assert "CREATE UNIQUE INDEX uq_scores_current" in sql
    assert "CREATE UNIQUE INDEX uq_profiles ON industry_profiles" in sql
    assert "COALESCE(workspace_id" in sql
    assert "trg_raw_observations_immutable_payload" in sql
    assert "prevent_raw_observation_payload_update" in sql
    assert "CREATE UNIQUE INDEX uq_scrape_job_metadata_celery" in sql
    assert "CREATE UNIQUE INDEX uq_scrape_job_metadata_river" in sql


def test_alembic_offline_downgrade_sql_drops_trigger_and_tables(capsys) -> None:
    cfg = Config(str(PYTHON_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PYTHON_ROOT / "alembic"))

    command.downgrade(cfg, "0001_initial_schema:base", sql=True)
    sql = capsys.readouterr().out

    assert "DROP TRIGGER IF EXISTS trg_raw_observations_immutable_payload" in sql
    assert "DROP TABLE raw_observations" in sql
    assert "DROP TABLE workspaces" in sql


def _cfg() -> Config:
    cfg = Config(str(PYTHON_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PYTHON_ROOT / "alembic"))
    return cfg


def test_migration_chain_has_a_single_linear_head(capsys) -> None:
    """0002 extends 0001 and 0003 extends 0002: one linear chain, no forks."""
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(_cfg())
    heads = script.get_heads()
    assert heads == ["0003_scrape_job_monitoring"]
    assert script.get_revision("0002_bulk_scrape_jobs").down_revision == "0001_initial_schema"
    assert (
        script.get_revision("0003_scrape_job_monitoring").down_revision
        == "0002_bulk_scrape_jobs"
    )


def test_alembic_offline_upgrade_includes_bulk_job_objects(capsys) -> None:
    command.upgrade(_cfg(), "head", sql=True)
    sql = capsys.readouterr().out

    assert "CREATE TABLE bulk_scrape_jobs" in sql
    assert "ck_bulk_jobs_status" in sql
    assert "CREATE INDEX ix_bulk_jobs_active" in sql
    assert "ALTER TABLE scrape_job_metadata ADD COLUMN parent_id" in sql
    assert "ALTER TABLE scrape_job_metadata ADD COLUMN max_attempts" in sql
    assert "CREATE INDEX ix_sjm_claimable" in sql
    assert "CREATE INDEX ix_sjm_retry_due" in sql
    assert "CREATE INDEX idx_observations_source_job ON raw_observations" in sql
    assert "FOREIGN KEY(parent_id) REFERENCES bulk_scrape_jobs" in sql
    # Additive only: the initial schema objects must still be created unchanged.
    assert "CREATE TABLE scrape_job_metadata" in sql
    assert "CREATE UNIQUE INDEX uq_scrape_job_metadata_celery" in sql


def test_alembic_offline_downgrade_of_bulk_revision_is_clean(capsys) -> None:
    command.downgrade(_cfg(), "0002_bulk_scrape_jobs:0001_initial_schema", sql=True)
    sql = capsys.readouterr().out

    assert "DROP TABLE bulk_scrape_jobs" in sql
    assert "ALTER TABLE scrape_job_metadata DROP COLUMN parent_id" in sql
    assert "DROP INDEX ix_sjm_claimable" in sql
    assert "DROP INDEX idx_observations_source_job" in sql
    assert "DROP CONSTRAINT fk_sjm_parent_bulk_job" in sql
    # Downgrading P12 must never touch the pre-existing schema.
    assert "DROP TABLE scrape_job_metadata" not in sql
    assert "DROP TABLE businesses" not in sql
