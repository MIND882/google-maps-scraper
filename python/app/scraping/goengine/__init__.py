"""Go scraping engine integration (P15).

The repository has always contained two scrapers: the original Go implementation at the
repo root and the Python port under ``app/scraping``. This package makes the Go one the
*primary* engine without deleting the Python one: it drives the existing Go binary as a
subprocess, streams its NDJSON results back into the platform's ingestion layer, and
converts its structured logs into live monitoring events.

Nothing here re-implements Google Maps scraping. ``app/scraping`` stays intact and remains
reachable through ``SCRAPE_ENGINE=python`` (or automatically, when the binary is absent).

Public surface:

* :func:`app.scraping.goengine.runner.run_go_scrape` — execute one scrape job.
* :func:`app.scraping.goengine.command.build_command` — the argv (pure, unit-tested).
* :func:`app.scraping.goengine.binary.probe` — is the engine installed, and which version.
"""

from app.scraping.goengine.binary import EngineProbe, probe, resolve_binary, resolve_engine
from app.scraping.goengine.command import (
    GoEngineCommand,
    GoEngineConfigError,
    build_command,
    build_input_text,
    engine_mode,
    sanitize_keyword,
    scroll_depth,
)
from app.scraping.goengine.errors import (
    GoEngineAttention,
    GoEngineCancelled,
    GoEngineCrashed,
    GoEngineError,
    GoEngineRateLimited,
    GoEngineTimeout,
    GoEngineUnavailable,
)
from app.scraping.goengine.protocol import (
    GoEngineLogRecord,
    classify_record,
    entry_to_place_entry,
    parse_entry_line,
    parse_log_line,
)
from app.scraping.goengine.runner import GoRunResult, GoRunStats, run_go_scrape

__all__ = [
    "EngineProbe",
    "GoEngineAttention",
    "GoEngineCancelled",
    "GoEngineCommand",
    "GoEngineConfigError",
    "GoEngineCrashed",
    "GoEngineError",
    "GoEngineLogRecord",
    "GoEngineRateLimited",
    "GoEngineTimeout",
    "GoEngineUnavailable",
    "GoRunResult",
    "GoRunStats",
    "build_command",
    "build_input_text",
    "classify_record",
    "engine_mode",
    "entry_to_place_entry",
    "parse_entry_line",
    "parse_log_line",
    "probe",
    "resolve_binary",
    "resolve_engine",
    "run_go_scrape",
    "sanitize_keyword",
    "scroll_depth",
]
