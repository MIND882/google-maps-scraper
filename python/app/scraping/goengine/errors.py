"""Typed failures of the Go engine.

Each error carries the same ``cause``/``hint`` contract the Python scraper already uses
(``app/scraping/errors.py``), so a rate limit reported by the Go engine and one reported by
HTTPX reach the API, the event stream and the dashboard with the same machine-readable code.

There is no retry logic here and none is intended: Google answering 429 is an external
condition. The correct response is to stop the engine, persist what was already collected and
surface the reason — not to loop, not to rotate proxies, not to loosen selectors.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - typing only
    from app.scraping.goengine.runner import GoRunStats


class GoEngineError(RuntimeError):
    """Base class for every Go engine failure."""

    cause = "engine_error"
    hint = "inspect the engine log tail in the job's monitoring events"

    def __init__(
        self,
        message: str,
        *,
        stats: GoRunStats | None = None,
        logs: tuple[str, ...] = (),
    ) -> None:
        super().__init__(message)
        self.stats = stats
        self.logs = logs

    def details(self) -> dict[str, Any]:
        data: dict[str, Any] = {"engine": "go", "cause": self.cause, "hint": self.hint}
        if self.stats is not None:
            data.update(self.stats.to_dict())
        if self.logs:
            data["log_tail"] = list(self.logs)[-5:]
        return data


class GoEngineUnavailable(GoEngineError):
    """The binary is missing or refused to run."""

    cause = "engine_missing"
    hint = "install the engine (python/Dockerfile builds it) or set SCRAPE_ENGINE=python"


class GoEngineRateLimited(GoEngineError):
    """The engine reported an HTTP 429/503/504 or a Google challenge page.

    Subclasses :class:`ValueError` semantics are *not* used on purpose: callers that already
    handle throttling look for ``cause == "rate_limited"`` / ``is_rate_limited`` helpers, and
    the exception type is kept distinct from a configuration error.
    """

    cause = "rate_limited"
    hint = (
        "Google is throttling this egress IP: lower GO_ENGINE_CONCURRENCY and the bulk "
        "submission rate, and retry later. Bypass is out of scope by policy."
    )

    def __init__(
        self,
        message: str,
        *,
        stats: GoRunStats | None = None,
        logs: tuple[str, ...] = (),
        status: int | None = None,
        kind: str = "rate_limited",
    ) -> None:
        super().__init__(message, stats=stats, logs=logs)
        self.status = status
        self.kind = kind


class GoEngineAttention(GoEngineError):
    """Google interrupted the engine (consent interstitial) without throttling it.

    Kept separate from :class:`GoEngineRateLimited` because the remedy differs — a consent
    wall is fixed with ``BROWSER_CONSENT_COOKIE`` or by the engine clicking it, not by lowering
    the request rate. Both are "Google did not answer" and neither is retried here.
    """

    cause = "consent_interstitial"
    hint = "set BROWSER_CONSENT_COOKIE (SOCS) or lower GO_ENGINE_CONCURRENCY; do not bypass checks"


class GoEngineTimeout(GoEngineError):
    """Wall-clock deadline reached: the engine was terminated and what streamed in is kept."""

    cause = "engine_timeout"
    hint = "raise GO_ENGINE_TIMEOUT_SECONDS or lower GO_ENGINE_DEPTH / the grid cell count"


class GoEngineCancelled(GoEngineError):
    """The job was cancelled while the engine was running."""

    cause = "cancelled"
    hint = "cancellation was requested; partial results collected before it are persisted"


class GoEngineCrashed(GoEngineError):
    """Non-zero exit, or an exit with no results and no explanation."""

    cause = "engine_crashed"
    hint = "check the browser runtime (Playwright Chromium) and the engine log tail"


@dataclass(slots=True)
class GoEngineLogTail:
    """Bounded ring of engine log lines kept for diagnostics."""

    limit: int = 200
    lines: list[str] = field(default_factory=list)

    def add(self, line: str) -> None:
        self.lines.append(line)
        if len(self.lines) > self.limit:
            del self.lines[: len(self.lines) - self.limit]

    def tail(self, count: int = 10) -> tuple[str, ...]:
        return tuple(self.lines[-count:]) if count else ()
