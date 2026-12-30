"""Subprocess lifecycle for the Go scraping engine.

Contract with the caller:

* Results are **streamed**, not batched at the end. The engine's ``-results`` file is tailed
  line by line while it runs, so a run that dies at business 4 000 still persisted 4 000.
* The engine's output (stdout merged with stderr) is drained on a reader thread. Blocking on a
  full pipe is the classic way to wedge a subprocess, and a wedged Chromium is far worse than a
  missed log line.
* Cancellation and timeouts kill the **process group**. ``gmaps`` drives Playwright, which
  spawns Chromium and the Node driver as children: killing only the Go process would leak
  browsers, and a worker recycled by ``worker_max_tasks_per_child`` would leave them behind.
  ``start_new_session=True`` is what makes ``killpg`` possible.
* Throttling stops the run. When a log line proves Google answered 429/503/504 or served a
  challenge page, the engine is terminated, what was collected is kept, and
  :class:`GoEngineRateLimited` is raised. No retry, no proxy rotation, no bypass.
"""

from __future__ import annotations

import os
import queue
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.core.logging import get_logger
from app.scraping.diagnostics import describe
from app.scraping.goengine.binary import probe
from app.scraping.goengine.command import (
    GoEngineConfigError,
    build_command,
    build_input_text,
    engine_mode,
    search_shape,
)
from app.scraping.goengine.errors import (
    GoEngineAttention,
    GoEngineCancelled,
    GoEngineCrashed,
    GoEngineRateLimited,
    GoEngineTimeout,
    GoEngineUnavailable,
)
from app.scraping.goengine.protocol import (
    GoEngineLogRecord,
    classify_record,
    entry_to_place_entry,
    parse_duration_ms,
    parse_entry_line,
    parse_log_line,
    places_found_delta,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from app.core.config import Settings
    from app.scraping.schemas import PlaceEntry, ScrapeJobSpec

logger = get_logger("app.scraping.goengine.runner")

BatchCallback = Callable[["list[PlaceEntry]"], None]
EventCallback = Callable[[str, dict[str, Any]], None]


class _ResultsTailer:
    """Incremental NDJSON reader for a file another process is still writing."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.pos = 0
        self.partial = b""
        self.malformed = 0

    def read(self, *, final: bool = False) -> list[str]:
        """Complete lines appended since the previous call.

        A trailing fragment is held back (it is half a JSON object) unless ``final``, in which
        case it is returned as-is so the caller can count it as malformed instead of losing it.
        """
        try:
            with open(self.path, "rb") as handle:
                handle.seek(self.pos)
                chunk = handle.read()
        except FileNotFoundError:
            return []
        except OSError as exc:  # pragma: no cover - transient filesystem error
            logger.warning("go_engine_results_read_failed", error=str(exc)[:200])
            return []

        if not chunk:
            return []

        self.pos += len(chunk)
        buffer = self.partial + chunk
        lines = buffer.split(b"\n")
        self.partial = b"" if buffer.endswith(b"\n") else lines.pop()
        decoded = [raw.decode("utf-8", "replace") for raw in lines]
        if final and self.partial:
            decoded.append(self.partial.decode("utf-8", "replace"))
            self.partial = b""
        return decoded


@dataclass(slots=True)
class GoRunStats:
    """Everything the dashboard and the event stream need about one engine run."""

    binary: str = ""
    version: str = ""
    #: transport the engine used: "browser" (Chromium) or "fast" (single HTTP request).
    transport: str = ""
    #: search shape requested: "grid" (bbox sweep, many requests) or "keyword" (one search).
    search_shape: str = ""
    argv_text: str = ""
    exit_code: int | None = None
    duration_ms: int = 0
    entries: int = 0
    places_found: int = 0
    log_lines: int = 0
    malformed_lines: int = 0
    error_lines: int = 0
    throttled_lines: int = 0
    attention: str = ""
    timed_out: bool = False
    cancelled: bool = False
    throttled: bool = False
    status: str = "running"
    reason: str = ""
    workdir: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "engine": "go",
            "binary": os.path.basename(self.binary) if self.binary else "",
            "version": self.version,
            "transport": self.transport,
            "search_shape": self.search_shape,
            "exit_code": self.exit_code,
            "duration_ms": self.duration_ms,
            "entries": self.entries,
            "places_found": self.places_found,
            "log_lines": self.log_lines,
            "malformed_lines": self.malformed_lines,
            "error_lines": self.error_lines,
            "throttled_lines": self.throttled_lines,
            "attention": self.attention,
            "timed_out": self.timed_out,
            "cancelled": self.cancelled,
            "status": self.status,
            "reason": self.reason[:300],
        }


@dataclass(slots=True)
class GoRunResult:
    entries: list[PlaceEntry] = field(default_factory=list)
    stats: GoRunStats = field(default_factory=GoRunStats)


def engine_env(settings: Settings) -> dict[str, str]:
    """Environment for the child: inherited, with telemetry pinned off.

    ``runner.Telemetry()`` posts to PostHog unless ``DISABLE_TELEMETRY=1`` (runner/runner.go),
    so a scraping fleet must never phone home per job. ``PLAYWRIGHT_*`` is only overridden when
    configured, leaving the image's own browser install in charge by default.
    """
    env = dict(os.environ)
    env["DISABLE_TELEMETRY"] = "1"
    if settings.go_engine_browsers_path:
        env["PLAYWRIGHT_BROWSERS_PATH"] = settings.go_engine_browsers_path
    if settings.go_engine_driver_path:
        env["PLAYWRIGHT_DRIVER_PATH"] = settings.go_engine_driver_path
    return env


def terminate_engine(proc: subprocess.Popen[str], grace_seconds: int) -> None:
    """SIGTERM the process group, then SIGKILL whatever survived the grace period."""
    if proc.poll() is not None:
        return
    try:
        target = os.getpgid(proc.pid)
    except (OSError, AttributeError):  # pragma: no cover - non-POSIX or reaped child
        target = proc.pid
    killer = getattr(os, "killpg", os.kill)

    def _signal(sig: int) -> bool:
        try:
            killer(target, sig)
            return True
        except (ProcessLookupError, PermissionError, OSError):
            return False

    if not _signal(signal.SIGTERM):
        return
    try:
        proc.wait(timeout=max(1, int(grace_seconds)))
        return
    except subprocess.TimeoutExpired:
        pass
    _signal(signal.SIGKILL)
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:  # pragma: no cover - unkillable child
        logger.error("go_engine_child_unkillable", pid=proc.pid)


def _drain_logs(
    records: queue.Queue, stats: GoRunStats
) -> list[tuple[GoEngineLogRecord, str]]:
    """Consume queued log lines, update counters, return (record, attention kind) pairs."""
    drained: list[tuple[GoEngineLogRecord, str]] = []
    while True:
        try:
            record = records.get_nowait()
        except queue.Empty:
            return drained
        kind = ""
        state = classify_record(record)
        if state is not None and state.needs_attention:
            kind = state.kind
            stats.throttled_lines += 1
        drained.append((record, kind))
        stats.log_lines += 1
        if record.is_error:
            stats.error_lines += 1
        found = places_found_delta(record)
        if found:
            stats.places_found += found
        if record.duration:
            parsed = parse_duration_ms(record.duration)
            if parsed:
                stats.duration_ms = max(stats.duration_ms, parsed)


def _consume_line(
    line: str,
    *,
    job_id: str,
    spec: ScrapeJobSpec,
    pending: list[PlaceEntry],
    collected: list[PlaceEntry],
    tailer: _ResultsTailer,
) -> None:
    raw = parse_entry_line(line)
    if raw is None:
        if line.strip():
            tailer.malformed += 1
        return
    entry = entry_to_place_entry(raw, job_id=job_id, keyword=spec.keyword)
    if entry is None:
        tailer.malformed += 1
        return
    pending.append(entry)
    collected.append(entry)


def _raise_for_status(stats: GoRunStats, collected: list[PlaceEntry]) -> None:
    """Translate the run into the platform's typed outcomes."""
    if stats.cancelled:
        raise GoEngineCancelled(
            f"engine cancelled after {len(collected)} businesses", stats=stats
        )
    if stats.attention in {"rate_limited", "blocked"}:
        raise GoEngineRateLimited(
            stats.reason or "Google throttled the engine", stats=stats, kind=stats.attention
        )
    if stats.attention == "consent":
        raise GoEngineAttention(stats.reason, stats=stats)
    if stats.timed_out:
        raise GoEngineTimeout(
            f"engine hit its wall-clock limit after {len(collected)} businesses", stats=stats
        )
    if not collected:
        if stats.exit_code not in (None, 0):
            stats.status = "engine_crashed"
            raise GoEngineCrashed(
                f"engine exited {stats.exit_code}: {stats.reason or 'no reason reported'}",
                stats=stats,
            )
        if stats.reason:
            stats.status = "engine_error"
            raise GoEngineCrashed(stats.reason, stats=stats)
    if stats.exit_code not in (None, 0) and collected:
        # Partial results are kept; the failure is still reported, never hidden.
        logger.warning("go_engine_failed_with_partial_results", exit_code=stats.exit_code)


def run_go_scrape(
    spec: ScrapeJobSpec,
    *,
    job_id: str,
    settings: Settings | None = None,
    on_batch: BatchCallback | None = None,
    on_event: EventCallback | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> GoRunResult:
    """Run one scrape job in the Go engine and stream its businesses back.

    ``on_batch`` is called as results land so the caller can persist them incrementally, and
    once more with the remainder; ``on_event`` receives ``(name, data)`` for monitoring.
    Entries are validated into :class:`PlaceEntry` here, so everything downstream stays
    engine-agnostic.
    """
    if settings is None:
        from app.core.config import get_settings

        settings = get_settings()

    engine = probe(settings)
    if not engine.available:
        raise GoEngineUnavailable(
            f"Go engine unavailable: {engine.error}", stats=GoRunStats(binary=engine.path or "")
        )

    workdir = tempfile.mkdtemp(prefix="gmaps-engine-")
    input_path = os.path.join(workdir, "queries.txt")
    results_path = os.path.join(workdir, "results.ndjson")

    try:
        with open(input_path, "w", encoding="utf-8") as handle:
            handle.write(build_input_text(spec.keyword, job_id))
        command = build_command(
            binary=engine.path or "",
            spec=spec,
            job_id=job_id,
            input_path=input_path,
            results_path=results_path,
            settings=settings,
        )
    except GoEngineConfigError as exc:
        shutil.rmtree(workdir, ignore_errors=True)
        raise GoEngineUnavailable(f"Go engine command refused: {exc}") from exc

    stats = GoRunStats(
        binary=engine.path or "",
        version=engine.version,
        transport=engine_mode(spec),
        search_shape=search_shape(spec),
        argv_text=command.argv_text,
        workdir=workdir,
    )
    tailer = _ResultsTailer(results_path)
    log_records: queue.Queue = queue.Queue()
    pending: list[PlaceEntry] = []
    collected: list[PlaceEntry] = []
    started = time.monotonic()
    batch_size = max(1, int(settings.go_engine_batch_size))

    def pump_logs() -> None:
        drained = _drain_logs(log_records, stats)
        for record, kind in drained:
            if kind:
                stats.throttled = True
                stats.attention = kind
                state = classify_record(record)
                stats.reason = f"{kind}: {describe(state)}" if state else kind
            elif record.is_error and not stats.reason:
                stats.reason = record.haystack()[:300]
            if record.is_error and on_event is not None:
                on_event(
                    "engine_log",
                    {
                        "level": record.level,
                        "msg": record.msg[:300],
                        "error": record.error[:300],
                        "kind": kind,
                    },
                )

    def emit_batch() -> None:
        if not pending:
            return
        batch = pending[:batch_size]
        del pending[:batch_size]
        if on_batch is not None:
            try:
                on_batch(batch)
            except Exception:
                logger.exception("go_engine_batch_callback_failed")
                raise

    proc = subprocess.Popen(  # noqa: S603 - argv built from a probed executable; never a shell
        list(command.argv),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        cwd=workdir,
        env=engine_env(settings),
        start_new_session=True,
    )

    def read_logs() -> None:
        stream = proc.stdout
        if stream is None:  # pragma: no cover - stdout is always a pipe here
            return
        for line in stream:
            record = parse_log_line(line)
            if record is not None:
                log_records.put(record)
        try:
            stream.close()
        except OSError:  # pragma: no cover
            pass

    reader = threading.Thread(target=read_logs, name="gmaps-engine-logs", daemon=True)
    reader.start()

    try:
        deadline = started + float(settings.go_engine_timeout_seconds)
        while True:
            for line in tailer.read():
                _consume_line(
                    line, job_id=job_id, spec=spec, pending=pending,
                    collected=collected, tailer=tailer,
                )
            while pending:
                emit_batch()
            pump_logs()

            if stats.throttled:
                stats.status = stats.attention or "rate_limited"
                terminate_engine(proc, settings.go_engine_grace_seconds)
                break
            if should_cancel is not None and should_cancel():
                stats.cancelled = True
                stats.status = "cancelled"
                terminate_engine(proc, settings.go_engine_grace_seconds)
                break
            if time.monotonic() >= deadline:
                stats.timed_out = True
                stats.status = "timeout"
                terminate_engine(proc, settings.go_engine_grace_seconds)
                break
            if proc.poll() is not None:
                break
            time.sleep(float(settings.go_engine_poll_seconds))

        if stats.exit_code is None:
            stats.exit_code = proc.poll()
        reader.join(timeout=5)
        for line in tailer.read(final=True):
            _consume_line(
                line, job_id=job_id, spec=spec, pending=pending,
                collected=collected, tailer=tailer,
            )
        pump_logs()
        while pending:
            emit_batch()
    finally:
        if proc.poll() is None:  # pragma: no cover - only if the loop raised
            terminate_engine(proc, settings.go_engine_grace_seconds)
        shutil.rmtree(workdir, ignore_errors=True)

    stats.duration_ms = int((time.monotonic() - started) * 1000)
    stats.malformed_lines = tailer.malformed
    stats.entries = len(collected)
    _raise_for_status(stats, collected)
    if stats.status == "running":
        # Reaching here means no failure condition applied: the crawl ended on its own.
        stats.status = "ok" if collected else "empty"
    return GoRunResult(entries=collected, stats=stats)
