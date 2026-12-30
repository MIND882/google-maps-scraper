"""Locating and probing the Go engine binary.

The engine is an ordinary executable, so availability is a runtime question, not an import
time one: a developer checkout without Go installed, a CI container, and the production image
all have to work. ``probe`` therefore answers "is it here, and what does it say" once, caches
the answer for a short TTL (a Celery worker handling thousands of jobs must not re-exec the
binary per job), and never raises.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING

from app.core.logging import get_logger

if TYPE_CHECKING:  # pragma: no cover - typing only
    from app.core.config import Settings

logger = get_logger("app.scraping.goengine.binary")

#: Where to look when ``GO_ENGINE_BINARY`` is only a name. Matches the install location used
#: by the image build (``python/Dockerfile`` copies it to /usr/local/bin) and by the root
#: Go Dockerfile (``/usr/bin/google-maps-scraper``).
FALLBACK_PATHS = (
    "/usr/local/bin/google-maps-scraper",
    "/usr/bin/google-maps-scraper",
    "./google-maps-scraper",
    "./build/google-maps-scraper",
)

#: ``-version`` prints ``<version>-<commit>`` (runner/runner.go); "(devel)" is what a build
#: from a checkout without tags reports, which is still proof the binary runs.
VERSION_FLAG = "-version"
PROBE_TIMEOUT_SECONDS = 15


@dataclass(frozen=True, slots=True)
class EngineProbe:
    """Cached result of one binary check."""

    available: bool = False
    path: str | None = None
    version: str = ""
    error: str = ""
    checked_at: float = 0.0

    def to_dict(self) -> dict[str, object]:
        return {
            "available": self.available,
            "path": self.path,
            "version": self.version,
            "error": self.error[:300],
            "checked_at": self.checked_at,
        }


def _executable(path: str) -> str | None:
    """``path`` if it exists and is executable, else ``None`` (PATH lookup first)."""
    found = shutil.which(path)
    if found:
        return found
    return path if os.path.isabs(path) and os.access(path, os.X_OK) else None


def resolve_binary(settings: Settings) -> str | None:
    """Absolute path of the engine binary, or ``None`` when it cannot be found.

    An explicit value containing a slash is honoured verbatim — if it is wrong, that is a
    misconfiguration and falling back to a different binary would hide it. The default name
    (or an empty setting) is allowed to walk :data:`FALLBACK_PATHS`.
    """
    configured = (settings.go_engine_binary or "").strip()
    if configured and (os.path.sep in configured or os.path.isabs(configured)):
        return _executable(configured)

    candidates = (configured,) + FALLBACK_PATHS if configured else (
        "google-maps-scraper",
    ) + FALLBACK_PATHS
    for candidate in candidates:
        found = _executable(candidate)
        if found:
            return found
    return None


def _read_version(path: str, timeout: int = PROBE_TIMEOUT_SECONDS) -> tuple[str, str]:
    try:
        completed = subprocess.run(  # noqa: S603 - path resolved above, no shell
            [path, VERSION_FLAG],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError:
        return "", "binary disappeared before it could be executed"
    except subprocess.TimeoutExpired:
        return "", f"-version did not return within {timeout}s"
    except Exception as exc:  # noqa: BLE001 - probing must never raise into a scrape
        return "", f"{type(exc).__name__}: {exc}"[:200]
    lines = [line.strip() for line in (completed.stdout or "").splitlines() if line.strip()]
    if completed.returncode != 0:
        return lines[-1] if lines else "", (completed.stderr or "").strip()[-200:] or (
            f"-version exited {completed.returncode}"
        )
    return (lines[-1] if lines else ""), ""


def check(settings: Settings) -> EngineProbe:
    """Run a fresh availability + version check."""
    path = resolve_binary(settings)
    if path is None:
        return EngineProbe(
            available=False,
            error=f"engine binary not found (GO_ENGINE_BINARY={settings.go_engine_binary!r})",
            checked_at=time.time(),
        )
    version, error = _read_version(path, settings.go_engine_probe_timeout_seconds)
    if error:
        return EngineProbe(
            available=False, path=path, version=version, error=error, checked_at=time.time()
        )
    return EngineProbe(
        available=True, path=path, version=version, checked_at=time.time()
    )


@lru_cache(maxsize=8)
def _cached(raw_binary: str, ttl: int) -> tuple[float, EngineProbe]:
    raise AssertionError("placeholder replaced by probe()")  # pragma: no cover


_CACHE: dict[tuple[str, int], tuple[float, EngineProbe]] = {}


def probe(settings: Settings | None = None, *, force: bool = False) -> EngineProbe:
    """Cached availability check. ``force=True`` re-runs it (used by the dashboard refresh)."""
    if settings is None:
        from app.core.config import get_settings

        settings = get_settings()
    key = (settings.go_engine_binary or "", int(settings.go_engine_probe_ttl_seconds))
    now = time.monotonic()
    cached = _CACHE.get(key)
    if cached is not None and not force and now - cached[0] < key[1]:
        return cached[1]
    result = check(settings)
    _CACHE[key] = (now, result)
    if not result.available:
        logger.info("go_engine_unavailable", error=result.error[:200])
    return result


def reset_probe_cache() -> None:
    """Drop the cached probe (tests, or after installing the binary in a live worker)."""
    _CACHE.clear()


def resolve_engine(settings: Settings | None = None, *, force: bool = False) -> str:
    """Which engine this job should use: ``"go"`` or ``"python"``.

    ``SCRAPE_ENGINE=go`` is honoured even when the binary is missing, so a misconfigured
    deployment fails loudly at run time instead of silently scraping with the other engine.
    ``auto`` is the opposite: it degrades to the Python port the moment the engine is absent,
    which is what keeps a plain ``pip install`` checkout working.
    """
    if settings is None:
        from app.core.config import get_settings

        settings = get_settings()
    if settings.scrape_engine == "python":
        return "python"
    if settings.scrape_engine == "go":
        return "go"
    return "go" if probe(settings, force=force).available else "python"
