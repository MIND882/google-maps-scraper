"""Decoding the Go engine's two output channels.

Two streams, two formats, deliberately separated by the driver:

* ``-results <file>`` receives ``jsonwriter`` output: one ``gmaps.Entry`` JSON object per
  line, written unbuffered as each place page finishes. This is the **data** channel.
* ``stdout``/``stderr`` receive ``log``'s slog JSON (plus the ASCII banner and the occasional
  plain-text warning from ``gmaps``). This is the **diagnostics** channel: progress hints and
  the only place a transport failure such as ``status code 429`` is ever mentioned, because
  scrapemate logs a failed job instead of delivering it to a writer.

Both parsers are tolerant by contract: an unparseable line is dropped, never fatal. The
alternative — treating log output as load-bearing — would turn a Go log-message rewording
into a scrape failure, which is exactly the kind of new failure mode monitoring must not add.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.scraping.diagnostics import classify_page, describe
from app.scraping.schemas import PlaceEntry

if TYPE_CHECKING:  # pragma: no cover - typing only
    from app.scraping.diagnostics import PageState

#: Keys that identify a results line as a ``gmaps.Entry`` rather than a stray object.
_ENTRY_KEYS = frozenset({"title", "link", "input_id", "place_id", "cid", "category"})

#: ``scrapemate`` builds its fetch error as ``fmt.Errorf("status code %d", ...)``.
_STATUS_CODE_RE = re.compile(r"status code (\d{3})", re.I)
_HTTP_STATUS_RE = re.compile(r"\b(?:HTTP|http)[ /]?(\d{3})\b")
_DURATION_RE = re.compile(r"(?P<value>\d+(?:\.\d+)?)(?P<unit>ms|s|m|h)\b")

#: Engine log evidence we are willing to report as Google refusing to answer.
_ENGINE_ATTENTION_KINDS = frozenset({"rate_limited", "blocked", "consent"})

#: Log messages the engine emits that are worth surfacing as progress.
_PLACES_FOUND_RE = re.compile(r"(\d+)\s+places? found", re.I)


@dataclass(frozen=True, slots=True)
class GoEngineLogRecord:
    """One parsed engine log line."""

    level: str = "INFO"
    msg: str = ""
    job_id: str = ""
    url: str = ""
    error: str = ""
    status: int | None = None
    duration: str = ""
    text: str = ""
    attrs: dict[str, Any] = field(default_factory=dict)

    @property
    def is_error(self) -> bool:
        return self.level.upper() in {"ERROR", "WARN", "WARNING"} or bool(self.error)

    def haystack(self) -> str:
        return " ".join(part for part in (self.error, self.msg, self.url, self.text) if part)


def _status_from_text(text: str) -> int | None:
    for pattern in (_STATUS_CODE_RE, _HTTP_STATUS_RE):
        match = pattern.search(text or "")
        if match:
            return int(match.group(1))
    return None


def parse_entry_line(line: str) -> dict[str, Any] | None:
    """Return the raw entry object, or ``None`` when the line is not business data."""
    stripped = (line or "").strip()
    if not stripped or not stripped.startswith("{"):
        return None
    try:
        obj = json.loads(stripped)
    except (ValueError, TypeError):
        return None
    if not isinstance(obj, dict):
        return None
    if not _ENTRY_KEYS.intersection(obj):
        return None
    return obj


def entry_to_place_entry(
    raw: dict[str, Any], *, job_id: str = "", keyword: str = ""
) -> PlaceEntry | None:
    """Validate one Go entry into the platform schema.

    ``input_id`` is what the Go seed job carried across the boundary — the Python
    ``scrape_job_metadata`` UUID (``runner.parseQueryLine`` splits ``query#!#id``, and
    ``gmaps.PlaceJob`` copies ``ParentID`` into ``Entry.ID``). A missing id is backfilled from
    the caller rather than dropped, so provenance never silently disappears.
    """
    data = dict(raw)
    if not str(data.get("input_id") or "").strip() and job_id:
        data["input_id"] = job_id
    if not str(data.get("search_query") or "").strip() and keyword:
        data["search_query"] = keyword
    try:
        entry = PlaceEntry.model_validate(data)
    except Exception:  # noqa: BLE001 - one malformed place must not lose the other 500
        return None
    # Same acceptance rule the Python place parser uses (place_parser.py): a record with no
    # title and no external identity is not a business, and ingesting it would create an
    # observation that the dedup resolver can never link to anything.
    if not (entry.title or entry.place_id or entry.data_id):
        return None
    return entry


def parse_log_line(line: str) -> GoEngineLogRecord | None:
    """Parse one engine log line (slog JSON, or plain text when it is not JSON)."""
    stripped = (line or "").strip()
    if not stripped:
        return None

    if stripped.startswith("{"):
        try:
            obj = json.loads(stripped)
        except (ValueError, TypeError):
            obj = None
        if isinstance(obj, dict):
            # A results-shaped object must never be mistaken for a log record.
            if _ENTRY_KEYS.intersection(obj) and "msg" not in obj:
                return None
            error = str(obj.get("error") or "")
            msg = str(obj.get("msg") or obj.get("message") or "")
            url = str(obj.get("url") or obj.get("jobURL") or "")
            status = obj.get("status_code") or obj.get("status")
            parsed_status: int | None = None
            if isinstance(status, int) and 100 <= status <= 599:
                parsed_status = status
            elif isinstance(status, str) and status.isdigit():
                parsed_status = None  # scrapemate uses status="failed"; not an HTTP code
            else:
                parsed_status = _status_from_text(f"{error} {msg}")
            return GoEngineLogRecord(
                level=str(obj.get("level") or "INFO"),
                msg=msg,
                job_id=str(obj.get("jobid") or obj.get("job_id") or ""),
                url=url,
                error=error,
                status=parsed_status,
                duration=str(obj.get("duration") or ""),
                text=stripped,
                attrs={
                    k: v
                    for k, v in obj.items()
                    if k not in {"time", "level", "msg", "error", "jobid", "job", "duration"}
                },
            )

    return GoEngineLogRecord(
        level="ERROR" if _looks_like_error(stripped) else "INFO",
        msg=stripped,
        status=_status_from_text(stripped),
        text=stripped,
    )


def _looks_like_error(text: str) -> bool:
    lowered = text.lower()
    return any(token in lowered for token in ("error", "failed", "panic", "429", "sorry"))


def classify_record(record: GoEngineLogRecord) -> PageState | None:
    """Map an engine log record onto the platform's existing page-state vocabulary.

    Reuses ``diagnostics.classify_page`` so a Go-side 429 and a Python-side 429 produce the
    same ``kind`` and the same operator-facing sentence — one monitoring vocabulary, not two.
    Only the *error text* is offered as markup, never the whole line, so a URL that merely
    contains the word "captcha" cannot manufacture a block report.
    """
    if not record.is_error and record.status is None:
        return None
    state = classify_page(url=record.url, html=record.error, status=record.status)
    # Only the three provable states survive. classify_page also answers "empty_page" or
    # "app_shell" for any text without content markers, which is a statement about a *page*
    # and would turn an unrelated Go error line into a throttling report.
    return state if state.kind in _ENGINE_ATTENTION_KINDS else None


def failure_reason(records: list[GoEngineLogRecord]) -> tuple[str, str]:
    """``(reason_code, message)`` for the most severe thing the engine reported."""
    for record in records:
        state = classify_record(record)
        if state is not None and state.needs_attention:
            return state.kind, describe(state)
    for record in records:
        if record.is_error:
            return "engine_error", record.haystack()[:500]
    return "engine_silent", "engine exited without results and without reporting a reason"


def places_found_delta(record: GoEngineLogRecord) -> int | None:
    """The ``N places found`` count ``gmaps.GmapJob.Process`` logs, when present."""
    match = _PLACES_FOUND_RE.search(record.msg or "")
    return int(match.group(1)) if match else None


def parse_duration_ms(value: str) -> int | None:
    """Best-effort duration parsing for Go's ``time.Duration`` strings (``1.2s``, ``45ms``)."""
    if not value:
        return None
    match = re.fullmatch(
        r"(?:(\d+(?:\.\d+)?)h)?(?:(\d+(?:\.\d+)?)m)?(?:(\d+(?:\.\d+)?)s)?"
        r"(?:(\d+(?:\.\d+)?)ms)?",
        value.strip(),
    )
    if match is None or not any(match.groups()):
        return None
    hours, minutes, seconds, millis = (float(g) if g else 0.0 for g in match.groups())
    return int(((hours * 3600 + minutes * 60 + seconds) * 1000) + millis)
