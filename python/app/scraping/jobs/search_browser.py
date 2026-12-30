"""Playwright browser-based Google Maps search (mirrors Go gmaps/job.go).

Playwright is an optional runtime dependency (``pip install ".[scraping]"``).

Why this module grew beyond "goto + query anchors": the Go reference in this repository
(`gmaps/job.go`) handles the consent interstitial (`clickRejectCookiesIfRequired`), sends a
normal desktop UA with Accept-Language, and waits/retries for content, while this port did
`goto(wait_until="domcontentloaded")` and queried the DOM on the next line. Google Maps is
a client-rendered SPA, so the result feed does not exist at DOMContentLoaded — an empty
list was the guaranteed outcome of the race, regardless of whether the selectors were
correct. The selectors themselves are byte-identical to the Go reference and are left
untouched; only navigation, waits and request headers changed.
"""

from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote_plus

from app.scraping.browser import (
    BrowserUnavailableError,
    launch_chromium,
    missing_package_error,
    new_browser_context,
)
from app.scraping.diagnostics import PageState, summarize_html
from app.scraping.diagnostics import classify_page as classify_html
from app.scraping.schemas import ScrapeJobSpec

# Kept identical to gmaps/job.go:165 (`div[role=feed] div[jsaction]>a`).
PLACE_LINK_SELECTOR = "div[role=feed] div[jsaction] > a"
FEED_SELECTOR = "div[role=feed]"
PLACE_URL_MARKER = "/maps/place/"

# Ported from gmaps/job.go clickRejectCookiesIfRequired.
REJECT_CONSENT_JS = """
() => {
  const form = document.querySelector('form[action*="consent.google"]');
  if (form) {
    const btn = form.querySelector('button, input[type="submit"]');
    if (btn) { btn.click(); return true; }
  }
  const buttons = document.querySelectorAll('button, input[type="submit"]');
  for (const btn of buttons) {
    const text = (btn.textContent || btn.value || '').toLowerCase();
    if (text.includes('reject') || text.includes('decline') || text.includes('ablehnen')
        || text.includes('nur notwendige') || text.includes('accept all')
        || text.includes('alle akzeptieren')) {
      btn.click();
      return true;
    }
  }
  return false;
}
"""


@dataclass
class SearchOutcome:
    """Discovery result plus the evidence needed to explain an empty list."""

    links: list[str] = field(default_factory=list)
    state: PageState | None = None
    summary: dict[str, int] = field(default_factory=dict)
    final_url: str = ""
    title: str = ""
    consent_clicked: bool = False
    scrolled_passes: int = 0
    http_status: int | None = None

    @property
    def explanation(self) -> str:
        if self.state is None:
            return "no page state captured"
        return f"{self.state.kind}: {self.state.evidence}"


def build_maps_search_url(
    spec: ScrapeJobSpec,
    *,
    lat: float | None = None,
    lon: float | None = None,
) -> str:
    """Build Google Maps search URL for browser navigation."""
    query = spec.keyword.strip()
    if query.startswith("https://www.google.com/maps/"):
        return query
    encoded = quote_plus(query)
    target_lat = lat if lat is not None else spec.lat
    target_lon = lon if lon is not None else spec.lon
    if target_lat is not None and target_lon is not None and spec.zoom > 0:
        return f"https://www.google.com/maps/search/{encoded}/@{target_lat},{target_lon},{spec.zoom}z"
    return f"https://www.google.com/maps/search/{encoded}?hl={spec.lang}"


def _wait_for_feed(page: Any, timeout_ms: int) -> bool:
    """Wait for the SPA to render the result feed (Playwright Page)."""
    try:
        page.wait_for_selector(FEED_SELECTOR, timeout=timeout_ms, state="attached")
        return True
    except Exception:  # noqa: BLE001 - Playwright raises TimeoutError
        return False


def _collect_links(page: Any, seen: set[str], links: list[str]) -> int:
    """Collect not-yet-seen place links from the current DOM (Playwright Page)."""
    anchors = page.locator(PLACE_LINK_SELECTOR)
    added = 0
    for idx in range(anchors.count()):
        href = anchors.nth(idx).get_attribute("href")
        if href and PLACE_URL_MARKER in href and href not in seen:
            seen.add(href)
            links.append(href)
            added += 1
    return added


def discover_place_links_detailed(
    spec: ScrapeJobSpec,
    *,
    lat: float | None = None,
    lon: float | None = None,
    headless: bool = True,
    feed_timeout_ms: int = 20_000,
) -> SearchOutcome:
    """Scrape place links and return the page-state evidence alongside them."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise missing_package_error() from exc

    url = build_maps_search_url(spec, lat=lat, lon=lon)
    seen: set[str] = set()
    links: list[str] = []
    outcome = SearchOutcome(final_url=url)
    http_status: int | None = None

    with sync_playwright() as p:
        browser = launch_chromium(p.chromium, headless=headless)
        context = new_browser_context(browser, lang=spec.lang)
        try:
            page = context.new_page()
            response = page.goto(
                url, wait_until="domcontentloaded", timeout=spec.timeout_seconds * 1000
            )
            # Playwright reports the main-document status; None on some redirects.
            http_status = getattr(response, "status", None) if response is not None else None
            outcome.http_status = http_status

            # A throttled answer can never yield results, so it is raised before any
            # waiting: reporting "0 links" here would be a false diagnosis.
            early = classify_html(page.url, page.title(), "", http_status)
            if early.kind == "rate_limited":
                raise BrowserUnavailableError(
                    f"Google rate-limited the search request: {early.evidence}",
                    cause="blocked_by_google",
                    hint=(
                        "external throttling, not a code fault: lower "
                        "BULK_GLOBAL_CONCURRENCY / BULK_WORKSPACE_CONCURRENCY and retry later"
                    ),
                )

            if not _wait_for_feed(page, feed_timeout_ms):
                html = page.content()
                state = classify_html(page.url, page.title(), html, http_status)
                if state.kind == "consent":
                    # Go does this too: dismiss the interstitial, then wait again.
                    outcome.consent_clicked = bool(page.evaluate(REJECT_CONSENT_JS))
                    try:
                        page.wait_for_load_state("domcontentloaded", timeout=15_000)
                    except Exception:  # noqa: BLE001
                        pass
                    _wait_for_feed(page, feed_timeout_ms)
                elif state.kind in ("blocked", "http_error", "rate_limited"):
                    # Same external family, different evidence: a challenged page can
                    # arrive with HTTP 200, and an error status can arrive with no markup.
                    raise BrowserUnavailableError(
                        f"Google refused the search request ({state.kind}): {state.evidence}",
                        cause="blocked_by_google",
                        hint=(
                            "external rate limiting, not a code fault: lower "
                            "BULK_GLOBAL_CONCURRENCY / BULK_WORKSPACE_CONCURRENCY, "
                            "add backoff between runs, and retry later"
                        ),
                    )
                outcome.state = classify_html(page.url, page.title(), page.content(), http_status)

            # Scroll the feed, stopping when a pass yields nothing new.
            previous_total = -1
            for _pass in range(max(1, spec.max_depth)):
                added = _collect_links(page, seen, links)
                outcome.scrolled_passes += 1
                if len(links) == previous_total and added == 0:
                    break
                previous_total = len(links)
                if page.locator(FEED_SELECTOR).count() == 0:
                    break
                feed = page.locator(FEED_SELECTOR)
                try:
                    feed.evaluate("el => el.scrollBy(0, el.scrollHeight)")
                except Exception:  # noqa: BLE001
                    break
                page.wait_for_timeout(1200)

            _collect_links(page, seen, links)
            html = page.content()
            outcome.links = links
            outcome.title = page.title()
            outcome.final_url = page.url
            outcome.summary = summarize_html(html)
            if outcome.state is None:
                outcome.state = classify_html(outcome.final_url, outcome.title, html, http_status)
        finally:
            context.close()
            browser.close()

    return outcome


def discover_place_links(
    spec: ScrapeJobSpec,
    *,
    lat: float | None = None,
    lon: float | None = None,
    headless: bool = True,
) -> list[str]:
    """Open Google Maps search in Chromium, scroll up to max_depth, and collect place URLs."""
    return discover_place_links_detailed(spec, lat=lat, lon=lon, headless=headless).links
