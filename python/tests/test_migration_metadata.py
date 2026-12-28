"""Offline migration SQL verification for Alembic 0001_initial_schema (P1)."""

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
