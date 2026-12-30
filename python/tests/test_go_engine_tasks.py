"""``execute_scrape_job`` driving the Go engine: streaming ingestion, events, fallback policy.

These exercise the real Celery task body against the real subprocess (the emulator from
``tests/support``), with only the database layer faked — the same convention the existing
scrape-task tests use. The point is the *wiring*: engine choice, incremental persistence,
monitoring events, and the rule that throttling is never retried through the other engine.
"""

import uuid
from unittest.mock import MagicMock, patch

import pytest

from app.core.config import Settings
from app.ingestion.writer import BatchIngestionResult, IngestionResult, IngestionStatus
from app.models.job import ScrapeJobMetadata
from app.scraping.errors import GoogleRateLimitedError
from app.scraping.goengine import binary as binary_module
from app.scraping.goengine.errors import GoEngineRateLimited
from app.scraping.schemas import PlaceEntry
from app.workers import scrape_tasks
from app.workers.pipeline import PipelineCounters
from app.workers.scrape_tasks import execute_scrape_job
from tests.support.fake_engine import write_fake_binary


@pytest.fixture(autouse=True)
def _fresh_probe_cache():
    binary_module.reset_probe_cache()
    yield
    binary_module.reset_probe_cache()


@pytest.fixture(autouse=True)
def _no_database_for_cancel_polling():
    """The cancellation poller opens its own session; keep tests off a real PostgreSQL."""
    with patch.object(scrape_tasks, "get_session_factory", lambda: MagicMock()):
        yield


def make_settings(tmp_path, *, mode="ok", count=4, **overrides: object) -> Settings:
    binary = write_fake_binary(tmp_path, mode=mode, count=count, step=0.005)
    base: dict[str, object] = {
        "scrape_engine": "go",
        "go_engine_binary": binary,
        "go_engine_poll_seconds": 0.01,
        "go_engine_grace_seconds": 2,
        "go_engine_timeout_seconds": 30,
        "go_engine_batch_size": 2,
        "go_engine_probe_ttl_seconds": 0,
    }
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]


def make_job() -> tuple[ScrapeJobMetadata, str]:
    ws_id = uuid.uuid4()
    job = ScrapeJobMetadata(
        id=uuid.uuid4(), workspace_id=ws_id, keyword="cafes mumbai", status="queued", result_count=0
    )
    return job, str(ws_id)


def fake_ingest(result: MagicMock):
    """Make the patched IngestionService count what it was handed, per call."""
    def _ingest(**kwargs: object) -> BatchIngestionResult:
        payloads = list(kwargs["payloads"])  # type: ignore[arg-type]
        result.calls.append(len(payloads))
        result.payloads.extend(payloads)
        return BatchIngestionResult(
            inserted=len(payloads),
            duplicate=0,
            failed=0,
            results=[
                IngestionResult(
                    status=IngestionStatus.INSERTED,
                    workspace_id=uuid.uuid4(),
                    payload_hash=f"h{i}",
                )
                for i in range(len(payloads))
            ],
        )

    return _ingest


def run_task(tmp_path, *, mode="ok", count=4, settings=None, **patches_ctx):
    job, ws = make_job()
    settings = settings or make_settings(tmp_path, mode=mode, count=count)
    session = MagicMock()
    session.get.return_value = job
    spec = scrape_tasks.ScrapeJobSpec(workspace_id=ws, keyword="cafes mumbai")

    ingest_result = MagicMock()
    ingest_result.calls = []
    ingest_result.payloads = []

    stack_patches = {
        "get_settings": lambda: settings,
        "process_workspace_observations": lambda *a, **k: PipelineCounters(
            normalized=1, classified=1, scored=1
        ),
    }
    stack_patches.update(patches_ctx)

    with patch.multiple(scrape_tasks, **stack_patches), patch.object(
        scrape_tasks.IngestionService, "ingest_batch", side_effect=fake_ingest(ingest_result)
    ), patch.object(scrape_tasks, "emit_event") as emitted:
        result = execute_scrape_job(
            spec, session=session, celery_task_id="celery-go", job_metadata_id=str(job.id)
        )
    return result, job, emitted, ingest_result, session


def test_go_entries_are_persisted_as_they_stream_not_only_at_exit(tmp_path) -> None:
    result, job, emitted, ingest, _session = run_task(tmp_path, mode="ok", count=6)

    assert result["engine"] == "go"
    assert result["observed"] == 6
    assert result["inserted"] == 6
    assert job.status == "completed"
    assert job.result_count == 6
    # batch_size=2 with six results proves more than one flush reached the database.
    assert len(ingest.calls) >= 2
    assert sum(ingest.calls) == 6
    assert all(call <= 2 for call in ingest.calls)  # go_engine_batch_size=2


def test_streamed_payloads_carry_the_python_job_id_and_the_platform_schema(tmp_path) -> None:
    _result, _job, _emitted, ingest, _session = run_task(tmp_path, mode="ok", count=3)
    first = ingest.payloads[0]
    assert first["title"] == "Cafe 1"
    assert first["input_id"] == str(_job.id)  # provenance survived the process boundary
    assert first["search_query"] == "cafes mumbai"
    # Go emits both longitude spellings; the schema normalises to the correct one.
    assert first["longitude"] == pytest.approx(72.901)
    assert "longtitude" not in first
    assert first["user_reviews"][0]["name"] == "Asha"


def test_monitoring_events_report_engine_results_and_keep_the_existing_vocabulary(
    tmp_path,
) -> None:
    _result, _job, emitted, _ingest, _session = run_task(tmp_path, mode="ok", count=4)
    types = [call.kwargs["event_type"] for call in emitted.call_args_list]

    assert "task_received" in types  # unchanged from P14
    assert "request_started" in types
    started = next(c for c in emitted.call_args_list if c.kwargs["event_type"] == "request_started")
    assert started.kwargs["data"]["engine"] == "go"
    assert "observations_saved" in types  # written per streamed batch
    assert "businesses_collected" in types
    assert "engine_reported" in types
    reported = [
        c for c in emitted.call_args_list if c.kwargs["event_type"] == "engine_reported"
    ]
    assert reported[0].kwargs["data"]["engine"] == "go"
    assert reported[0].kwargs["data"]["status"] == "ok"
    # grid vs keyword is the load-on-Google dimension; this spec asked for one keyword.
    assert reported[0].kwargs["data"]["search_shape"] == "keyword"
    assert reported[0].kwargs["data"]["transport"] == "browser"
    assert reported[0].kwargs["data"]["entries"] == 4
    assert reported[0].kwargs["data"]["exit_code"] == 0
    assert "job_completed" in types


def test_email_extraction_is_not_duplicated_when_the_engine_already_did_it(tmp_path) -> None:
    settings = make_settings(tmp_path, mode="ok", count=2)
    with patch.object(scrape_tasks, "fetch_website_emails") as fetch:
        result, _job, _emitted, _ingest, _session = _run_with_settings(
            tmp_path, settings, mode="ok"
        )
    assert fetch.called is False
    assert result["engine"] == "go"
    # The engine's own -email output is preserved.
    assert _ingest.payloads[0]["emails"] == ["team@example.test"]


def _run_with_settings(tmp_path, settings: Settings, *, mode="ok", count=3):
    return run_task(tmp_path, mode=mode, count=count, settings=settings)


def test_rate_limited_run_fails_the_job_and_never_retries_through_python(tmp_path) -> None:
    job, ws = make_job()
    settings = make_settings(tmp_path, mode="rate_limited")
    session = MagicMock()
    session.get.return_value = job
    spec = scrape_tasks.ScrapeJobSpec(workspace_id=ws, keyword="cafes mumbai")

    with (
        patch.object(scrape_tasks, "get_settings", lambda: settings),
        patch.object(
            scrape_tasks, "_collect_entries", side_effect=AssertionError("python engine ran")
        ),
        patch.object(scrape_tasks, "emit_event"),
        pytest.raises(GoEngineRateLimited),
    ):
        execute_scrape_job(spec, session=session, job_metadata_id=str(job.id))

    assert job.status == "failed"
    # No businesses were invented: nothing reached ingestion.
    assert job.result_count == 0


def test_collected_records_survive_a_late_rate_limit(tmp_path) -> None:
    """Partial work is persisted *before* the failure is raised.

    Nothing already scraped is lost when Google starts answering 429.
    """
    job, ws = make_job()
    settings = make_settings(tmp_path, mode="partial", count=4)
    session = MagicMock()
    session.get.return_value = job
    spec = scrape_tasks.ScrapeJobSpec(workspace_id=ws, keyword="cafes mumbai")
    ingest = MagicMock()
    ingest.calls = []
    ingest.payloads = []

    with (
        patch.object(scrape_tasks, "get_settings", lambda: settings),
        patch.object(scrape_tasks.IngestionService, "ingest_batch",
                     side_effect=fake_ingest(ingest)),
        patch.object(scrape_tasks, "emit_event"),
        pytest.raises(GoEngineRateLimited),
    ):
        execute_scrape_job(spec, session=session, job_metadata_id=str(job.id))

    assert sum(ingest.calls) >= 1
    assert job.status == "failed"
    # The count written to the row reflects what is actually in the database.
    assert job.result_count == sum(ingest.calls) == 2


def test_engine_crash_falls_back_to_the_python_port_for_that_attempt(tmp_path) -> None:
    settings = make_settings(tmp_path, mode="crash")
    job, ws = make_job()
    session = MagicMock()
    session.get.return_value = job
    spec = scrape_tasks.ScrapeJobSpec(workspace_id=ws, keyword="cafes mumbai")
    python_entry = PlaceEntry(title="Python Cafe", place_id="ChIJPY", latitude=1.0, longitude=2.0)
    ingest = MagicMock()
    ingest.calls = []
    ingest.payloads = []

    with (
        patch.object(scrape_tasks, "get_settings", lambda: settings),
        patch.object(scrape_tasks, "_collect_entries", return_value=[python_entry]) as collect,
        patch.object(
            scrape_tasks.IngestionService, "ingest_batch", side_effect=fake_ingest(ingest)
        ),
        patch.object(scrape_tasks, "emit_event") as emitted,
        patch.object(scrape_tasks, "process_workspace_observations",
                     return_value=PipelineCounters(normalized=1)),
    ):
        result = execute_scrape_job(spec, session=session, job_metadata_id=str(job.id))

    assert collect.called
    assert result["engine"] == "python"
    assert result["observed"] == 1
    types = [c.kwargs["event_type"] for c in emitted.call_args_list]
    assert "engine_reported" in types
    reported = [c for c in emitted.call_args_list if c.kwargs["event_type"] == "engine_reported"]
    assert len(reported) == 1  # one durable record per engine run, not one per stage
    assert reported[0].kwargs["data"]["fallback"] is True
    assert reported[0].kwargs["data"]["status"] == "engine_crashed"
    assert reported[0].kwargs["level"] == "warn"


def test_fallback_can_be_switched_off(tmp_path) -> None:
    settings = make_settings(tmp_path, mode="crash", go_engine_fallback_to_python=False)
    job, ws = make_job()
    session = MagicMock()
    session.get.return_value = job
    spec = scrape_tasks.ScrapeJobSpec(workspace_id=ws, keyword="cafes mumbai")

    with (
        patch.object(scrape_tasks, "get_settings", lambda: settings),
        patch.object(scrape_tasks, "_collect_entries",
                     side_effect=AssertionError("python engine ran")),
        patch.object(scrape_tasks, "emit_event"),
        pytest.raises(Exception, match="exited 3"),
    ):
        execute_scrape_job(spec, session=session, job_metadata_id=str(job.id))
    assert job.status == "failed"


def test_python_engine_is_used_when_no_binary_exists(tmp_path) -> None:
    settings = make_settings(
        tmp_path, mode="ok", scrape_engine="auto",
        go_engine_binary=str(tmp_path / "definitely-not-here"),
    )
    job, ws = make_job()
    session = MagicMock()
    session.get.return_value = job
    spec = scrape_tasks.ScrapeJobSpec(workspace_id=ws, keyword="cafes mumbai")
    python_entry = PlaceEntry(title="Python Cafe", place_id="ChIJPY")
    ingest = MagicMock()
    ingest.calls = []
    ingest.payloads = []

    with (
        patch.object(scrape_tasks, "get_settings", lambda: settings),
        patch.object(scrape_tasks, "_collect_entries", return_value=[python_entry]),
        patch.object(
            scrape_tasks.IngestionService, "ingest_batch", side_effect=fake_ingest(ingest)
        ),
        patch.object(scrape_tasks, "emit_event") as emitted,
        patch.object(scrape_tasks, "process_workspace_observations",
                     return_value=PipelineCounters()),
    ):
        result = execute_scrape_job(spec, session=session, job_metadata_id=str(job.id))

    assert result["engine"] == "python"
    started = next(
        c for c in emitted.call_args_list if c.kwargs["event_type"] == "request_started"
    )
    assert started.kwargs["data"]["engine"] == "python"


def test_rate_limit_error_cause_is_reported_through_the_shared_contract(tmp_path) -> None:
    """Whatever the engine, the platform-facing reason code stays ``rate_limited``."""
    settings = make_settings(tmp_path, mode="rate_limited")
    job, ws = make_job()
    session = MagicMock()
    session.get.return_value = job
    spec = scrape_tasks.ScrapeJobSpec(workspace_id=ws, keyword="cafes mumbai")
    emitted = []

    def capture(**kwargs):
        emitted.append(kwargs)

    with (
        patch.object(scrape_tasks, "get_settings", lambda: settings),
        patch.object(scrape_tasks, "_collect_entries", side_effect=AssertionError("no")),
        patch.object(scrape_tasks, "emit_event", side_effect=capture),
        pytest.raises(GoEngineRateLimited),
    ):
        execute_scrape_job(spec, session=session, job_metadata_id=str(job.id))

    failed = [e for e in emitted if e["event_type"] == "job_failed"]
    assert failed, "the job must be reported as failed"
    data = failed[0]["data"]
    assert data["error_type"] == "GoEngineRateLimited"
    assert data["cause"] == "rate_limited"
    assert "429" in failed[0]["message"] or "429" in str(data.get("error"))
    assert GoogleRateLimitedError.cause == "rate_limited"  # the shared vocabulary
