"""Keyword parsing, cleaning and validation for bulk scrape submissions.

Pure functions only: no database, no settings import, no I/O. Everything the
platform needs to turn pasted text or an uploaded TXT/CSV file into a validated,
deduplicated keyword list lives here so it is exhaustively unit-testable.

Design notes
------------
* Keywords are never silently truncated. A keyword longer than
  ``limits.max_keyword_length`` is *rejected* (with a reason) instead of shortened,
  because shortening a query would scrape something the user did not ask for.
* The keyword ceiling is a policy input (``limits.max_keywords``); this module only
  reports what it found. ``app.bulk.scheduling`` turns that into accept/reject.
* De-duplication is case-insensitive and whitespace-normalized, preserving the
  first-seen order so submissions stay predictable for the user.
"""

import csv
import io
from collections.abc import Iterable
from dataclasses import dataclass, field

# Header aliases that identify the keyword column in an uploaded CSV.
KEYWORD_HEADER_ALIASES: frozenset[str] = frozenset(
    {
        "keyword",
        "keywords",
        "query",
        "queries",
        "search",
        "search query",
        "search_query",
        "search term",
        "search_term",
        "term",
        "q",
        "company",
        "business type",
    }
)

# Encoding artifacts removed without counting the line as invalid.
_INVISIBLE = dict.fromkeys(map(ord, "\ufeff\u200b\u200c\u200d\u2060"))

_MAX_REJECTED_SAMPLES = 5


class BulkKeywordError(ValueError):
    """Raised when a keyword submission violates a configured limit."""

    def __init__(self, message: str, *, accepted: int = 0, limit: int = 0) -> None:
        super().__init__(message)
        self.message = message
        self.accepted = accepted
        self.limit = limit

    def to_dict(self) -> dict[str, object]:
        return {"detail": self.message, "accepted": self.accepted, "limit": self.limit}


@dataclass(frozen=True, slots=True)
class KeywordLimits:
    """Effective, already-resolved limits for one submission."""

    max_keywords: int
    max_keyword_length: int
    max_lines: int


@dataclass(frozen=True, slots=True)
class KeywordParseReport:
    """Explainable account of what happened to every submitted line."""

    lines_read: int = 0
    rows_read: int = 0
    accepted: int = 0
    empty: int = 0
    duplicate: int = 0
    too_long: int = 0
    invalid: int = 0
    truncated: bool = False
    column_used: int | None = None
    rejected_samples: tuple[str, ...] = ()

    @property
    def rejected(self) -> int:
        return self.too_long + self.invalid

    def to_dict(self) -> dict[str, object]:
        return {
            "lines_read": self.lines_read,
            "rows_read": self.rows_read,
            "accepted": self.accepted,
            "empty": self.empty,
            "duplicate": self.duplicate,
            "too_long": self.too_long,
            "invalid": self.invalid,
            "rejected": self.rejected,
            "truncated": self.truncated,
            "column_used": self.column_used,
            "rejected_samples": list(self.rejected_samples),
        }


@dataclass(frozen=True, slots=True)
class ParsedKeywords:
    keywords: tuple[str, ...]
    report: KeywordParseReport

    def __len__(self) -> int:
        return len(self.keywords)


@dataclass(slots=True)
class _Collector:
    """Accumulates normalized, deduplicated keywords while counting rejections."""

    limits: KeywordLimits
    keywords: list[str] = field(default_factory=list)
    seen: set[str] = field(default_factory=set)
    empty: int = 0
    duplicate: int = 0
    too_long: int = 0
    invalid: int = 0
    samples: list[str] = field(default_factory=list)

    def _reject(self, raw: str, *, counter: str) -> None:
        setattr(self, counter, getattr(self, counter) + 1)
        if len(self.samples) < _MAX_REJECTED_SAMPLES:
            preview = raw[:60] + "…" if len(raw) > 60 else raw
            self.samples.append(preview)

    def add(self, raw: str) -> None:
        text = normalize_keyword(raw)
        if not text:
            self.empty += 1
            return
        if len(text) > self.limits.max_keyword_length:
            self._reject(raw, counter="too_long")
            return
        marker = text.casefold()
        if marker in self.seen:
            self.duplicate += 1
            return
        self.seen.add(marker)
        self.keywords.append(text)


def normalize_keyword(raw: str) -> str:
    """Trim, drop invisible artifacts, reject control chars, collapse inner spaces."""
    if not isinstance(raw, str):
        return ""
    text = raw.translate(_INVISIBLE).replace("\r", " ").replace("\n", " ").replace("\t", " ")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        # Control characters signal a binary/corrupt payload rather than a keyword.
        return ""
    text = " ".join(text.split())
    if not any(ch.isalnum() for ch in text):
        # Lines like "---", ",," or "•" carry no searchable term.
        return ""
    return text


def clean_keywords(values: Iterable[str], *, limits: KeywordLimits) -> ParsedKeywords:
    """Validate/trim/dedupe an iterable of raw keyword strings (e.g. a JSON array)."""
    collector = _Collector(limits=limits)
    rows = 0
    for value in values:
        rows += 1
        collector.add(value if isinstance(value, str) else str(value))
    return ParsedKeywords(
        keywords=tuple(collector.keywords),
        report=KeywordParseReport(
            lines_read=rows,
            rows_read=rows,
            accepted=len(collector.keywords),
            empty=collector.empty,
            duplicate=collector.duplicate,
            too_long=collector.too_long,
            invalid=collector.invalid,
            rejected_samples=tuple(collector.samples),
        ),
    )


def parse_keyword_lines(text: str, *, limits: KeywordLimits) -> ParsedKeywords:
    """Parse pasted text or a TXT upload: one keyword per line."""
    collector = _Collector(limits=limits)
    lines_read = 0
    truncated = False
    for line in io.StringIO(text):
        lines_read += 1
        if lines_read > limits.max_lines:
            truncated = True
            break
        collector.add(line)
    return ParsedKeywords(
        keywords=tuple(collector.keywords),
        report=KeywordParseReport(
            lines_read=lines_read,
            rows_read=lines_read,
            accepted=len(collector.keywords),
            empty=collector.empty,
            duplicate=collector.duplicate,
            too_long=collector.too_long,
            invalid=collector.invalid,
            truncated=truncated,
            rejected_samples=tuple(collector.samples),
        ),
    )


def detect_keyword_column(header: list[str]) -> int | None:
    """Return the index of a keyword-like header cell, or None if the row is data."""
    for index, cell in enumerate(header):
        if normalize_keyword(cell).casefold() in KEYWORD_HEADER_ALIASES:
            return index
    return None


def parse_keyword_csv(
    text: str,
    *,
    limits: KeywordLimits,
    column: int | None = None,
) -> ParsedKeywords:
    """Parse a CSV upload: one keyword per row.

    Column selection order: explicit ``column`` → detected keyword header → column 0.
    Quoted values containing commas, BOMs and CRLF endings are all handled.
    """
    reader = csv.reader(io.StringIO(text, newline=""))
    rows: list[list[str]] = []
    truncated = False
    for row in reader:
        if len(rows) >= limits.max_lines:
            truncated = True
            break
        rows.append(row)

    if not rows:
        return ParsedKeywords(
            keywords=(),
            report=KeywordParseReport(truncated=truncated),
        )

    used = column
    body = rows
    if used is None:
        used = detect_keyword_column(rows[0])
        if used is not None:
            body = rows[1:]  # header row consumed
        else:
            used = 0

    collector = _Collector(limits=limits)
    for row in body:
        if used < len(row):
            collector.add(row[used])
        else:
            collector.empty += 1

    return ParsedKeywords(
        keywords=tuple(collector.keywords),
        report=KeywordParseReport(
            lines_read=len(rows),
            rows_read=len(body),
            accepted=len(collector.keywords),
            empty=collector.empty,
            duplicate=collector.duplicate,
            too_long=collector.too_long,
            invalid=collector.invalid,
            truncated=truncated,
            column_used=used,
            rejected_samples=tuple(collector.samples),
        ),
    )


def parse_keyword_upload(
    filename: str,
    content: str,
    *,
    limits: KeywordLimits,
    column: int | None = None,
) -> ParsedKeywords:
    """Dispatch a pasted/uploaded blob by file type (CSV aware, TXT/plain default)."""
    if filename.lower().endswith(".csv"):
        return parse_keyword_csv(content, limits=limits, column=column)
    return parse_keyword_lines(content, limits=limits)
