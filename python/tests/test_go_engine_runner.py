"""The Go engine as a real subprocess: streaming, cancellation, throttling, crash, timeout.

Every case here spawns ``tests/support/fake_go_engine.py`` through a shell wrapper, so the code
under test is the actual ``subprocess.Popen`` / NDJSON tail / ``killpg`` path rather than a
mocked one. The emulator reproduces the shapes the Go binary produces (``jsonwriter`` NDJSON in
the ``-results`` file, slog JSON on stdout, ``status code 429`` in a ``job finished`` line),
because this sandbox has no Go toolchain and no route to Google — see
``docs/go-scraping-engine.md`` for what that boundary means for the claims in this file.
"""

import glob
import json
import os
import signal
import subprocess
import time
import uuid

import pytest

from app.core.config import Settings
from app.scraping.goengine import binary as binary_module
from app.scraping.goengine.errors import (
    GoEngineAttention,
    GoEngineCancelled,
    GoEngineCrashed,
    GoEngineRateLimited,
    GoEngineTimeout,
    GoEngineUnavailable,
)
from app.scraping.goengine.runner import run_go_scrape
from app.scraping.schemas import ScrapeJobSpec
from tests.support.fake_engine import write_fake_binary

WS = "6f6f6f6f-0000-4000-8000-000000000001"


@pytest.fixture(autouse=True)
def _clear_probe_cache():
    binary_module.reset_probe_cache()
    yield
    binary_module.reset_probe_cache()


def engine_settings(
    tmp_path,
    *,
    mode: str = "ok",
    count: int = 3,
    step: float = 0.01,
    env: dict[str, str] | None = None,
    **overrides: object,
) -> Settings:
    binary = write_fake_binary(tmp_path, mode=mode, count=count, step=step, env=env)
    base: dict[str, object] = {
        "scrape_engine": "go",
        "go_engine_binary": binary,
        "go_engine_poll_seconds": 0.01,
        "go_engine_grace_seconds": 2,
        "go_engine_timeout_seconds": 5,
        "go_engine_batch_size": 100,
        "go_engine_probe_ttl_seconds": 0,
    }
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]


def job_spec(**overrides: object) -> ScrapeJobSpec:
    base: dict[str, object] = {
        "workspace_id": WS,
        "keyword": "cafes mumbai",
        "lat": 19.076,
        "lon": 72.877,
    }
    base.update(overrides)
    return ScrapeJobSpec(**base)  # type: ignore[arg-type]


def test_run_streams_ndjson_results_into_place_entries_with_the_job_id_attached(tmp_path) -> None:
    settings = engine_settings(tmp_path, mode="ok", count=4)
    job_id = str(uuid.uuid4())
    result = run_go_scrape(job_spec(), job_id=job_id, settings=settings)

    assert [entry.title for entry in result.entries] == ["Cafe 1", "Cafe 2", "Cafe 3", "Cafe 4"]
    # The Python job UUID rode along as query#!#id and came back in entry.input_id.
    assert all(entry.input_id == job_id for entry in result.entries)
    assert all(entry.search_query == "cafes mumbai" for entry in result.entries)
    assert result.entries[0].longitude == pytest.approx(72.901)
    # Reviews arrive PascalCase from gmaps.Review; they must not silently become empty objects.
    assert result.entries[0].user_reviews[0].name == "Asha"
    assert result.stats.to_dict() | {} and result.stats.exit_code == 0
    assert result.stats.status == "ok"
    assert result.stats.entries == 4
    assert result.stats.places_found == 4  # counted from "N places found" log lines
    assert result.stats.log_lines >= 5
    assert result.stats.duration_ms >= 0


def test_the_engine_is_handed_json_results_in_a_file_and_telemetry_off(tmp_path) -> None:
    dump = tmp_path / "argv.json"
    settings = engine_settings(tmp_path, mode="ok", count=1, env={"FAKE_GO_ENGINE_DUMP": str(dump)})
    run_go_scrape(job_spec(), job_id="job-dump", settings=settings)
    seen = json.loads(dump.read_text())

    assert seen["disable_telemetry"] == "1"  # runner.Telemetry() would otherwise post to PostHog
    argv = " ".join(seen["argv"])
    assert "-json" in argv and "-results" in argv
    # Results must not share stdout with the slog stream, and the Go database runner must stay
    # switched off so persistence remains Python-owned.
    assert "-results=stdout" not in argv
    assert "-dsn" not in argv and "-web" not in argv and "-proxies" not in argv
    assert seen["input"].strip().endswith("#!#job-dump")


def test_batches_are_handed_over_as_they_land_not_only_at_the_end(tmp_path) -> None:
    settings = engine_settings(tmp_path, mode="ok", count=7, step=0.02)
    batches: list[int] = []
    run_go_scrape(
        job_spec(), job_id="job-batch", settings=settings,
        on_batch=lambda items: batches.append(len(items)),
    )
    assert sum(batches) == 7
    assert len(batches) > 1  # genuinely incremental, i.e. usable for live progress
    assert max(batches) <= settings.go_engine_batch_size


def test_malformed_and_foreign_lines_are_counted_not_ingested(tmp_path) -> None:
    settings = engine_settings(tmp_path, mode="malformed", count=3)
    result = run_go_scrape(job_spec(), job_id="job-malformed", settings=settings)
    assert [entry.title for entry in result.entries] == ["Cafe 1", "Cafe 2", "Cafe 3"]
    # the truncated line and the {"unexpected":true} object are both rejected
    assert result.stats.malformed_lines == 2


def test_http_429_in_the_engine_log_is_rate_limiting_never_unknown(tmp_path) -> None:
    settings = engine_settings(tmp_path, mode="rate_limited")
    with pytest.raises(GoEngineRateLimited) as excinfo:
        run_go_scrape(job_spec(), job_id="job-429", settings=settings)

    error = excinfo.value
    assert error.cause == "rate_limited"
    assert error.stats is not None
    assert error.stats.throttled_lines == 1
    assert error.stats.status == "rate_limited"
    assert error.stats.throttled is True
    # A 429 must *stop* the run: either the engine exited on its own right after logging it, or
    # the driver SIGTERMed it. A hang or a silent success would both be wrong here.
    assert error.stats.exit_code in (0, -signal.SIGTERM, -signal.SIGKILL)
    assert error.stats.exit_code is not None
    assert "429" in str(error)
    # One operator-facing sentence for both engines.
    assert "NOT a parsing or provisioning failure" in str(error)


def test_consent_interstitial_is_reported_as_consent_not_as_rate_limiting(tmp_path) -> None:
    # gmaps/job.go clicks the consent form itself (clickRejectCookiesIfRequired), so this is a
    # classification test for the case where that was not enough - not a claim that Google
    # actually serves consent here (this sandbox has no route to Google at all).
    settings = engine_settings(tmp_path, mode="consent")
    with pytest.raises(GoEngineAttention) as excinfo:
        run_go_scrape(job_spec(), job_id="job-consent", settings=settings)
    assert excinfo.value.cause == "consent_interstitial"
    assert excinfo.value.stats is not None
    assert excinfo.value.stats.attention == "consent"
    assert "consent" in str(excinfo.value)


def test_results_collected_before_a_429_are_handed_over_before_the_raise(tmp_path) -> None:
    settings = engine_settings(tmp_path, mode="partial", count=6)
    streamed: list[int] = []
    with pytest.raises(GoEngineRateLimited) as excinfo:
        run_go_scrape(
            job_spec(), job_id="job-partial", settings=settings,
            on_batch=lambda items: streamed.append(len(items)),
        )
    assert sum(streamed) >= 1  # partial work reached the caller (and therefore the DB)
    assert excinfo.value.stats is not None
    assert excinfo.value.stats.entries == sum(streamed)


def test_crash_with_nonzero_exit_is_reported_with_the_exit_code(tmp_path) -> None:
    settings = engine_settings(tmp_path, mode="crash")
    with pytest.raises(GoEngineCrashed) as excinfo:
        run_go_scrape(job_spec(), job_id="job-crash", settings=settings)
    assert excinfo.value.stats is not None
    assert excinfo.value.stats.exit_code == 3
    assert "exited 3" in str(excinfo.value)


def test_wall_clock_timeout_kills_the_whole_process_group(tmp_path) -> None:
    pids = tmp_path / "child.pids"
    settings = engine_settings(
        tmp_path, mode="child", timeout=3, env={"FAKE_GO_ENGINE_PIDS": str(pids)}
    )
    with pytest.raises(GoEngineTimeout) as excinfo:
        run_go_scrape(job_spec(), job_id="job-hang", settings=settings)

    stats = excinfo.value.stats
    assert stats is not None and stats.timed_out is True
    assert stats.entries == 2  # whatever streamed in before the hang is kept

    child_pid = int(pids.read_text().strip())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        alive = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(child_pid)], capture_output=True, text=True
        ).stdout.strip()
        # A zombie is a dead process still waiting to be reaped by its (killed) parent.
        if alive == "" or "Z" in alive:
            break
        time.sleep(0.1)
    assert alive in ("", "Z"), f"grandchild {child_pid} survived the engine being stopped"


def test_cancellation_stops_the_engine_and_keeps_collected_records(tmp_path) -> None:
    settings = engine_settings(tmp_path, mode="ok", count=200, step=0.05)
    streamed: list[int] = []
    started = time.monotonic()

    def cancelled() -> bool:
        return time.monotonic() - started > 0.3

    with pytest.raises(GoEngineCancelled) as excinfo:
        run_go_scrape(
            job_spec(), job_id="job-cancel", settings=settings,
            on_batch=lambda items: streamed.append(len(items)),
            should_cancel=cancelled,
        )
    assert sum(streamed) >= 1
    assert excinfo.value.stats is not None
    assert excinfo.value.stats.cancelled is True
    assert time.monotonic() - started < 3  # it actually stopped, it did not finish on its own


def test_missing_binary_produces_an_actionable_error(tmp_path) -> None:
    settings = Settings(
        scrape_engine="go",
        go_engine_binary=str(tmp_path / "not-installed"),
        go_engine_probe_ttl_seconds=0,
    )
    with pytest.raises(GoEngineUnavailable, match="Go engine unavailable"):
        run_go_scrape(job_spec(), job_id="job-missing", settings=settings)


def test_work_directory_is_removed_even_when_the_engine_fails(tmp_path) -> None:
    settings = engine_settings(tmp_path, mode="crash")
    # A relative assertion, because a previous aborted pytest run (Ctrl-C, OOM kill) can leave
    # work directories behind that this test must not be blamed for.
    before = set(glob.glob("/tmp/gmaps-engine-*"))
    with pytest.raises(GoEngineCrashed) as excinfo:
        run_go_scrape(job_spec(), job_id="job-clean", settings=settings)
    workdir = excinfo.value.stats.workdir if excinfo.value.stats else ""
    assert workdir and not os.path.exists(workdir)
    assert set(glob.glob("/tmp/gmaps-engine-*")) <= before


def test_no_engine_processes_are_left_behind_after_a_normal_run(tmp_path) -> None:
    settings = engine_settings(tmp_path, mode="ok", count=2)
    run_go_scrape(job_spec(), job_id="job-leak", settings=settings)
    time.sleep(0.1)
    listing = subprocess.run(
        ["ps", "-eo", "args"], capture_output=True, text=True
    ).stdout
    assert "fake_go_engine.py" not in listing


def test_probe_reports_the_version_string_and_caches(tmp_path) -> None:
    settings = engine_settings(tmp_path, mode="ok")
    first = binary_module.probe(settings)
    assert first.available is True
    assert first.version == "(devel)-deadbeef"
    assert binary_module.resolve_engine(settings) == "go"

    engine_settings(tmp_path, mode="ok")
    broken_binary = write_fake_binary(tmp_path / "other", mode="ok", name="missing-here")
    os.unlink(broken_binary)
    second = binary_module.probe(
        Settings(
            scrape_engine="auto",
            go_engine_binary=broken_binary,
            go_engine_probe_ttl_seconds=0,
        )
    )
    assert second.available is False
    assert "not found" in second.error
    # auto must degrade to the Python engine, go must not silently change behaviour.
    assert binary_module.resolve_engine(
        Settings(scrape_engine="auto", go_engine_binary=broken_binary)
    ) == "python"
    assert binary_module.resolve_engine(
        Settings(scrape_engine="go", go_engine_binary=broken_binary)
    ) == "go"
    del first, second


def test_empty_but_clean_run_is_reported_as_empty_not_as_success(tmp_path) -> None:
    settings = engine_settings(tmp_path, mode="ok", count=0)
    result = run_go_scrape(job_spec(), job_id="job-empty", settings=settings)
    assert result.entries == []
    assert result.stats.status == "empty"
