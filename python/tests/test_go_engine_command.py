"""The Go engine command surface: argv, input format, and what must never be sent."""

import pytest

from app.core.config import Settings
from app.scraping.goengine.command import (
    GoEngineConfigError,
    build_command,
    build_input_line,
    build_input_text,
    engine_mode,
    sanitize_keyword,
    scroll_depth,
    search_shape,
)
from app.scraping.schemas import ScrapeJobSpec

WS = "6f6f6f6f-0000-4000-8000-000000000001"


def settings(**overrides: object) -> Settings:
    base = {
        "scrape_engine": "go",
        "go_engine_binary": "gmaps",
        "go_engine_concurrency": 2,
        "go_engine_inactivity_seconds": 120,
    }
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]


def spec(**overrides: object) -> ScrapeJobSpec:
    base: dict[str, object] = {"workspace_id": WS, "keyword": "cafes mumbai", "lang": "en"}
    base.update(overrides)
    return ScrapeJobSpec(**base)  # type: ignore[arg-type]


def command(**kwargs: object):
    kwargs.setdefault("spec", spec())
    kwargs.setdefault("binary", "/usr/local/bin/gmaps")
    kwargs.setdefault("job_id", "11111111-1111-4111-8111-111111111111")
    kwargs.setdefault("input_path", "/tmp/in/queries.txt")
    kwargs.setdefault("results_path", "/tmp/in/results.ndjson")
    kwargs.setdefault("settings", settings())
    return build_command(**kwargs)  # type: ignore[arg-type]


def as_flags(cmd) -> dict[str, str]:
    """Flag name -> value for ``-flag=value`` arguments; booleans map to ``""``."""
    out: dict[str, str] = {}
    for arg in cmd.argv[1:]:
        name, _, value = arg.lstrip("-").partition("=")
        out[name] = value
    return out


def test_binary_is_argv_zero_and_results_go_to_a_file_not_stdout() -> None:
    cmd = command()
    assert cmd.argv[0] == "/usr/local/bin/gmaps"
    flags = as_flags(cmd)
    # log/ writes slog JSON to stdout, so sharing stdout with results would interleave two
    # formats on one descriptor. The results file is the only data channel.
    assert flags["results"].endswith("results.ndjson")
    assert flags["results"] != "stdout"
    assert flags["json"] == ""


def test_python_job_id_crosses_the_boundary_through_the_query_delimiter() -> None:
    job_id = "11111111-1111-4111-8111-111111111111"
    cmd = command(job_id=job_id)
    # runner.parseQueryLine splits "query#!#id" and uses the id as the seed job ID; gmaps
    # .PlaceJob then copies ParentID into Entry.ID, i.e. into the "input_id" JSON key.
    assert cmd.input_text == f"cafes mumbai#!#{job_id}\n"


def test_input_line_without_a_job_id_is_just_the_query() -> None:
    assert build_input_line("cafes", "") == "cafes"


def test_keyword_cannot_smuggle_a_second_query_or_a_fake_job_id() -> None:
    # A newline would be read by the Go scanner as an extra query, and a delimiter would be
    # read as *its* job id - so both are neutralised before the file is written.
    assert sanitize_keyword("pub\n#!#deadbeef\tnew  line") == "pub  deadbeef new line"
    assert "\n" not in sanitize_keyword("a\nb") and "#!#" not in sanitize_keyword("a#!#b")
    line = build_input_line("evil#!#injected", "job-9")
    assert line == "evil injected#!#job-9"
    assert build_input_text("x\ny", "job-9") == "x y#!#job-9\n"


def test_blank_keyword_is_refused_rather_than_scraping_everything() -> None:
    with pytest.raises(GoEngineConfigError, match="empty"):
        build_input_text("   \n  ", "job-1")


def test_depth_floor_lifts_the_port_default_without_overriding_an_explicit_choice() -> None:
    cfg = settings(go_engine_depth_floor=10)
    # ScrapeJobSpec.max_depth defaults to 1 (tuned for the Python crawler). The Go engine
    # scrolls the feed -depth times, so 1 would make Go collect strictly less than the Go CLI.
    assert scroll_depth(spec(), cfg) == 10
    assert scroll_depth(spec(max_depth=25), cfg) == 25
    assert scroll_depth(spec(max_depth=1), settings(go_engine_depth_floor=3)) == 3


def test_geo_and_zoom_are_passed_together_as_the_go_runner_expects() -> None:
    flags = as_flags(command(spec=spec(lat=19.076, lon=72.877, zoom=14)))
    assert flags["geo"] == "19.076,72.877"
    assert flags["zoom"] == "14"


def test_fast_mode_requires_coordinates_because_the_pb_template_needs_them() -> None:
    # CreateSeedJobs errors out with "geo coordinates are required in fast mode"; refusing here
    # turns that into a Python-side failure before a subprocess is spawned.
    with pytest.raises(GoEngineConfigError, match="lat/lon"):
        command(spec=spec(fast_mode=True))
    flags = as_flags(command(spec=spec(fast_mode=True, lat=19.0, lon=72.0, radius_meters=3000)))
    assert flags["fast-mode"] == ""
    assert flags["radius"] == "3000.0"


def test_grid_and_fast_mode_are_mutually_exclusive_just_like_the_go_cli() -> None:
    # runner/filerunner.go: "-fast-mode cannot be used together with -grid-bbox".
    flags = as_flags(
        command(spec=spec(fast_mode=True, grid_bbox="18.9,72.7,19.2,73.0", grid_cell_km=1.5))
    )
    assert "fast-mode" not in flags
    assert flags["grid-bbox"] == "18.9,72.7,19.2,73.0"
    assert flags["grid-cell"] == "1.5"
    assert engine_mode(spec(fast_mode=True, grid_bbox="18.9,72.7,19.2,73.0")) == "grid"


def test_search_shape_reports_the_request_load_the_job_causes() -> None:
    """grid vs keyword is the "how many times did we ask Google" label on the dashboard."""
    assert search_shape(spec()) == "keyword"
    # A pinned map location is still ONE search, scrolled: not a sweep.
    assert search_shape(spec(latitude=19.0760, longitude=72.8777, zoom_level=13)) == "keyword"
    assert search_shape(spec(grid_bbox="18.9,72.7,19.2,73.0", grid_cell_km=1.5)) == "grid"

    # The label must agree with the argv actually built, or the dashboard lies about load: a
    # job reported as "keyword" may not be sending -grid-bbox, and vice versa.
    swept = spec(grid_bbox="18.9,72.7,19.2,73.0", grid_cell_km=1.5)
    flat = spec(latitude=19.0760, longitude=72.8777, zoom_level=13)
    assert "grid-bbox" in as_flags(command(spec=swept))
    assert "grid-bbox" not in as_flags(command(spec=flat))


def test_proxies_are_refused_not_dropped() -> None:
    # Policy: no proxy rotation. Silently ignoring spec.proxies would run a job whose
    # behaviour differs from what the caller asked for.
    with pytest.raises(GoEngineConfigError, match="proxy rotation is disabled"):
        command(spec=spec(proxies=["http://user:pass@host:8080"]))


def test_operational_extra_args_are_allowed_but_the_isolation_flags_are_not() -> None:
    cmd = command(settings=settings(go_engine_extra_args="-pages-per-browser=2"))
    assert "-pages-per-browser=2" in cmd.argv
    for forbidden in ("-dsn=postgres://x", "-web=true", "-proxies=socks5://y"):
        with pytest.raises(GoEngineConfigError, match="not overridable"):
            command(settings=settings(go_engine_extra_args=forbidden))


def test_exit_on_inactivity_is_forwarded_so_a_hung_run_ends_inside_go() -> None:
    flags = as_flags(command(settings=settings(go_engine_inactivity_seconds=45)))
    assert flags["exit-on-inactivity"] == "45s"


def test_telemetry_and_database_runner_flags_are_absent() -> None:
    flags = as_flags(command())
    # -dsn switches the binary to its own River/database runner (separate schema, separate
    # queue); the platform must stay on Celery + PostgreSQL through P2 ingestion.
    assert "dsn" not in flags
    assert "web" not in flags
    assert "produce" not in flags


def test_email_and_extra_reviews_are_forwarded() -> None:
    flags = as_flags(command(spec=spec(extract_email=True, extract_extra_reviews=True)))
    assert flags["email"] == ""
    assert flags["extra-reviews"] == ""


def test_language_and_concurrency_are_configurable_and_guarded() -> None:
    flags = as_flags(command(spec=spec(lang="de"), settings=settings(go_engine_concurrency=3)))
    assert flags["lang"] == "de"
    assert flags["c"] == "3"
    # The Go binary panics on -c < 1, so the setting itself is the guard.
    with pytest.raises(ValueError, match="greater than or equal to 1"):
        settings(go_engine_concurrency=0)


def test_argv_text_is_quoted_for_logs() -> None:
    cmd = command(spec=spec(keyword="cafes 'mumbai'"))
    assert cmd.argv_text.startswith("/usr/local/bin/gmaps -input=")
