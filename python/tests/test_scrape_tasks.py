"""Tests for Celery scrape task lifecycle & wiring into P2 IngestionService."""

import uuid
from unittest.mock import MagicMock, patch

import pytest

from app.ingestion.writer import BatchIngestionResult
from app.models.job import ScrapeJobMetadata
from app.scraping.schemas import PlaceEntry, ScrapeJobSpec
from app.workers.pipeline import PipelineCounters
from app.workers.scrape_tasks import execute_scrape_job


def test_execute_scrape_job_wires_scraper_to_p2_ingestion() -> None:
    ws_id = uuid.uuid4()
    job_id = uuid.uuid4()
    existing_job = ScrapeJobMetadata(
        id=job_id,
        workspace_id=ws_id,
        keyword="cafes mumbai",
        status="queued",
        result_count=0,
    )
    spec = ScrapeJobSpec(
        workspace_id=str(ws_id),
        keyword="cafes mumbai",
        fast_mode=True,
    )

    session = MagicMock()
    session.get.return_value = existing_job
    fake_entry = PlaceEntry(
        title="Test Cafe",
        place_id="ChIJTEST",
        latitude=19.07,
        longitude=72.87,
    )
    fake_batch = BatchIngestionResult(inserted=1, duplicate=0, failed=0)

    with (
        patch("app.workers.scrape_tasks._collect_entries", return_value=[fake_entry]),
        patch("app.workers.scrape_tasks.IngestionService") as mock_ingestion_cls,
        patch(
            "app.workers.scrape_tasks.process_workspace_observations",
            return_value=PipelineCounters(normalized=1, classified=1, scored=1),
        ) as mock_pipeline,
    ):
        mock_ingestion_cls.return_value.ingest_batch.return_value = fake_batch
        result = execute_scrape_job(
            spec,
            session=session,
            celery_task_id="celery-123",
            job_metadata_id=str(job_id),
        )

    assert result["job_metadata_id"] == str(job_id)
    assert result["workspace_id"] == str(ws_id)
    assert result["status"] == "completed"
    assert result["result_count"] == 1
    assert result["normalized"] == 1
    assert result["classified"] == 1
    assert result["scored"] == 1
    assert mock_pipeline.called
    assert existing_job.status == "completed"
    assert existing_job.result_count == 1
    assert existing_job.celery_task_id == "celery-123"
    # No duplicate ScrapeJobMetadata added.
    assert not session.add.called


def test_execute_scrape_job_marks_existing_record_failed_on_error() -> None:
    ws_id = uuid.uuid4()
    job_id = uuid.uuid4()
    existing_job = ScrapeJobMetadata(
        id=job_id,
        workspace_id=ws_id,
        keyword="cafes",
        status="queued",
        result_count=0,
    )
    spec = ScrapeJobSpec(workspace_id=str(ws_id), keyword="cafes", fast_mode=True)

    session = MagicMock()
    session.get.return_value = existing_job

    with (
        patch("app.workers.scrape_tasks._collect_entries", side_effect=RuntimeError("boom")),
        pytest.raises(RuntimeError, match="boom"),
    ):
        execute_scrape_job(
            spec,
            session=session,
            celery_task_id="celery-err",
            job_metadata_id=str(job_id),
        )

    assert session.rollback.called
    assert existing_job.status == "failed"


def test_execute_scrape_job_rejects_cross_workspace_job_metadata() -> None:
    other_job = ScrapeJobMetadata(
        id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        keyword="secret",
        status="queued",
        result_count=0,
    )
    spec = ScrapeJobSpec(workspace_id=str(uuid.uuid4()), keyword="cafes", fast_mode=True)

    session = MagicMock()
    session.get.return_value = other_job

    with pytest.raises(ValueError, match="different workspace"):
        execute_scrape_job(
            spec,
            session=session,
            job_metadata_id=str(other_job.id),
        )
