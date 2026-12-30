"""Command construction for the Go scraping engine (pure: no I/O, no subprocess).

Everything the driver needs to know about the Go CLI lives here, derived from the code in
this repository rather than from the README:

* ``runner/runner.go`` declares the flags and picks ``RunModeFile`` when ``-input`` is set
  and ``-dsn`` is not — so the integration must never pass ``-dsn`` (that switches the
  binary to its own database runner, which writes to the Go schema and bypasses P2).
* ``runner/filerunner`` reads one query per line, splitting ``query#!#id`` so the caller
  chooses the seed job ID; ``gmaps.GmapJob`` then becomes ``PlaceJob.ParentID`` and lands in
  every result as ``input_id``. That is how a Python job id survives the process boundary.
* ``-json`` selects ``jsonwriter``, which ``json.Encoder``-writes one object per line
  straight to ``-results`` (an ``*os.File``, unbuffered) — hence a tailable NDJSON file.
* ``log`` writes slog JSON to **stdout**, so results must go to a *file*: the two streams
  never share a descriptor and a corrupt log line can never be mistaken for a business.

Deliberately never passed: ``-proxies`` (``ScrapeJobSpec.proxies`` is ignored — the platform
policy is no proxy rotation) and ``-dsn``/``-web``/``-aws-*``.
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - typing only
    from app.core.config import Settings
    from app.scraping.schemas import ScrapeJobSpec

#: Delimiter understood by ``runner.parseQueryLine`` (``strings.Cut`` on the FIRST hit).
ID_DELIMITER = "#!#"

#: Version flag declared in ``runner/runner.go`` (``-version``).
VERSION_FLAG = "-version"


class GoEngineConfigError(ValueError):
    """The job cannot be expressed as a valid Go engine command."""


@dataclass(frozen=True, slots=True)
class GoEngineCommand:
    """A fully-rendered invocation. ``input_text`` is written to ``input_path`` by the runner."""

    argv: tuple[str, ...]
    input_text: str
    input_path: str
    results_path: str
    #: Human-readable rendering for the monitoring stream and logs (no secrets exist here,
    #: but it stays short on purpose: a bulk keyword can be long).
    argv_text: str = field(default="", compare=False)

    def __post_init__(self) -> None:
        if not self.argv_text:  # noqa: PLR0912 - trivial derived field
            object.__setattr__(self, "argv_text", " ".join(shlex.quote(a) for a in self.argv))


def sanitize_keyword(keyword: str) -> str:
    """Make a user keyword safe for the Go input format.

    ``parseQueryLine`` splits on the first ``#!#`` and rejects an empty query, so a keyword
    containing the delimiter (or only whitespace around it) must not reach the file: the
    delimiter would be read as a job id, and a newline would be read as a second query.
    """
    cleaned = " ".join((keyword or "").split())
    return cleaned.replace(ID_DELIMITER, " ")


def build_input_line(keyword: str, job_id: str) -> str:
    """One NDJSON input line: ``query#!#<python job id>``.

    ``job_id`` is the ``scrape_job_metadata`` UUID, so ``entry.input_id`` inside the results
    file is the same id the API, the dashboard and the event stream use.
    """
    safe = sanitize_keyword(keyword)
    if not safe:
        raise GoEngineConfigError("keyword is empty after sanitising; nothing to scrape")
    safe_id = job_id.strip().replace(" ", "").replace(ID_DELIMITER, "")
    return f"{safe}{ID_DELIMITER}{safe_id}" if safe_id else safe


def build_input_text(keyword: str, job_id: str) -> str:
    """The complete ``-input`` file body for one job (one query, newline terminated)."""
    return f"{build_input_line(keyword, job_id)}\n"


def _flag(name: str, value: object) -> str:
    return f"-{name}={value}"


def scroll_depth(spec: ScrapeJobSpec, settings: Settings) -> int:
    """Feed scroll passes handed to Go's ``-depth``.

    ``ScrapeJobSpec.max_depth`` defaults to 1 because that is what the Python port needs, but
    ``gmaps.GmapJob.BrowserActions`` stops scrolling after ``-depth`` passes, so honouring a
    literal 1 would silently make the Go engine collect less than the Go CLI's own default (10,
    ``runner/runner.go``). The floor therefore raises the default without ever overriding a
    caller who explicitly asked for a deeper or shallower crawl: if the spec says more than the
    platform default, the spec wins.
    """
    requested = max(1, int(spec.max_depth))
    floor = max(1, int(settings.go_engine_depth_floor))
    return max(requested, floor) if requested <= 1 else requested


def build_command(  # noqa: PLR0913 - one command builder mirrors one CLI surface
    *,
    binary: str,
    spec: ScrapeJobSpec,
    job_id: str,
    input_path: str,
    results_path: str,
    settings: Settings,
) -> GoEngineCommand:
    """Render the argv for one scrape job.

    ``spec.max_depth`` (scroll passes over the result feed) is the pagination knob in browser
    mode; in fast mode Google returns one page per request and ``-radius`` filters it, exactly
    as the Python port does.
    """
    if spec.proxies:
        # Policy, not a limitation: the platform must not rotate egress to dodge limits.
        # Silent dropping would be worse than a loud refusal, so callers get an error
        # rather than a run whose behaviour differs from what was requested.
        raise GoEngineConfigError(
            "the Go engine refuses spec.proxies: proxy rotation is disabled platform-wide"
        )

    argv: list[str] = [binary]
    grid = bool(spec.grid_bbox)

    # Fast mode and grid scraping are mutually exclusive in the Go runner
    # (runner/filerunner.go: "-fast-mode cannot be used together with -grid-bbox").
    fast_mode = bool(spec.fast_mode) and not grid

    argv.append(_flag("input", input_path))
    argv.append(_flag("results", results_path))
    argv.append("-json")
    argv.append(_flag("lang", spec.lang or "en"))
    argv.append(_flag("depth", scroll_depth(spec, settings)))
    argv.append(_flag("c", max(1, int(settings.go_engine_concurrency))))
    argv.append(_flag("exit-on-inactivity", f"{int(settings.go_engine_inactivity_seconds)}s"))

    if spec.lat is not None and spec.lon is not None:
        argv.append(_flag("geo", f"{spec.lat},{spec.lon}"))
        argv.append(_flag("zoom", int(spec.zoom)))

    if grid:
        argv.append(_flag("grid-bbox", spec.grid_bbox))
        argv.append(_flag("grid-cell", float(spec.grid_cell_km)))
    elif fast_mode:
        # Fast mode builds a /maps/search request from a pb= template: geo is mandatory.
        if spec.lat is None or spec.lon is None:
            raise GoEngineConfigError(
                "fast mode needs lat/lon (the Go runner rejects -fast-mode without -geo)"
            )
        if spec.radius_meters:
            argv.append(_flag("radius", float(spec.radius_meters)))

    if fast_mode:
        argv.append("-fast-mode")
    if spec.extract_email:
        argv.append("-email")
    if spec.extract_extra_reviews:
        argv.append("-extra-reviews")
    if settings.go_engine_disable_page_reuse:
        argv.append("-disable-page-reuse")
    if settings.go_engine_browser_pool_size > 0:
        argv.append(_flag("browser-pool-size", int(settings.go_engine_browser_pool_size)))
    if settings.go_engine_pages_per_browser > 0:
        argv.append(_flag("pages-per-browser", int(settings.go_engine_pages_per_browser)))

    for extra in shlex.split(settings.go_engine_extra_args or ""):
        if extra.partition("=")[0].lstrip("-") in {"dsn", "web", "proxies", "input", "results"}:
            raise GoEngineConfigError(f"-{extra.split('=', 1)[0].lstrip('-')} is not overridable")
        argv.append(extra)

    return GoEngineCommand(
        argv=tuple(argv),
        input_text=build_input_text(spec.keyword, job_id),
        input_path=input_path,
        results_path=results_path,
    )


def search_shape(spec: ScrapeJobSpec) -> str:
    """`grid` or `keyword` — how many Google requests this job is about to make.

    Kept separate from :func:`engine_mode` (which describes the transport) because the two are
    orthogonal and matter for different reasons: a grid sweep of a bbox is many searches, and
    that is the number an operator needs when deciding whether a job is hammering Google.
    """
    return "grid" if spec.grid_bbox else "keyword"


def engine_mode(spec: ScrapeJobSpec) -> str:
    """`fast` / `grid` / `browser` — the label reported to the dashboard."""
    if spec.grid_bbox:
        return "grid"
    if spec.fast_mode:
        return "fast"
    return "browser"
