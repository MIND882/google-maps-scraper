"""Tests for Celery scrape task wiring into P2 IngestionService (P3)."""

import uuid
from unittest.mock import MagicMock, patch

from app.ingestion.writer import BatchIngestionResult
from app.scraping.schemas import PlaceEntry, ScrapeJobSpec
from app.workers.scrape_tasks import execute_scrape_job


def test_execute_scrape_job_wires_scraper_to_p2_ingestion() -> None:
    ws_id = uuid.uuid4()
    spec = ScrapeJobSpec(
        workspace_id=str(ws_id),
        keyword="cafes mumbai",
        fast_mode=True,
    )

    session = MagicMock()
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
    ):
        mock_ingestion_cls.return_value.ingest_batch.return_value = fake_batch
        result = execute_scrape_job(spec, session=session, celery_task_id="celery-123")

    assert result["workspace_id"] == str(ws_id)
    assert result["status"] == "completed"
    assert result["inserted"] == 1
    assert result["duplicate"] == 0
    assert result["failed"] == 0
    assert mock_ingestion_cls.return_value.ingest_batch.called
    call_kwargs = mock_ingestion_cls.return_value.ingest_batch.call_args.kwargs
    assert call_kwargs["workspace_id"] == ws_id
    assert call_kwargs["search_query"] == "cafes mumbai"
    assert call_kwargs["payloads"][0]["place_id"] == "ChIJTEST"
