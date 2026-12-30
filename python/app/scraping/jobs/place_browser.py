"""Playwright browser-based place detail extraction (mirrors Go gmaps/place.go)."""

from app.scraping.browser import launch_chromium, missing_package_error, new_browser_context
from app.scraping.diagnostics import classify_page, describe
from app.scraping.parsers.place_parser import parse_place_json
from app.scraping.schemas import PlaceEntry

# Ported from gmaps/place.go `const js`. Google stores the place payload inside
# APP_INITIALIZATION_STATE[3] as a *nested* array whose JSON string sits at index 6
# (then 5) — the Go comment states this explicitly. The previous port scanned
# APP_INITIALIZATION_STATE[3] itself for strings, a shape Google does not produce, so it
# returned null and Browser Mode reported "APP_INITIALIZATION_STATE not found".
# The direct scan is kept as a fallback so a future shape change degrades instead of
# yielding nothing.
EXTRACT_APP_STATE_JS = """
() => {
  const state = window.APP_INITIALIZATION_STATE;
  if (!state || !state[3]) {
    return null;
  }
  const appState = state[3];
  const marker = ")]}'";
  const isJson = (value) => typeof value === 'string' && value.startsWith(marker);
  const keys = Array.isArray(appState)
    ? appState.map((_, index) => index)
    : Object.keys(appState);
  for (const key of keys) {
    const arr = appState[key];
    if (!Array.isArray(arr)) {
      continue;
    }
    for (const idx of [6, 5, 3, 4]) {
      if (isJson(arr[idx])) {
        return arr[idx];
      }
    }
  }
  for (const idx of [6, 5, 3, 4, 7, 8]) {
    if (isJson(appState[idx])) {
      return appState[idx];
    }
  }
  return null;
}
"""

# Attempts mirror gmaps/place.go extractJSON (maxRetries = 2, reload in between).
DEFAULT_ATTEMPTS = 2


class BrowserPageUnavailableError(RuntimeError):
    """Google served a consent interstitial or a block page instead of a place."""

    def __init__(self, message: str, *, kind: str, url: str) -> None:
        super().__init__(message)
        self.kind = kind
        self.url = url


def _classify(page, status: int | None = None) -> str:  # noqa: ANN001 - Playwright Page
    """Classify the rendered page; raise when it is not a content page at all."""
    try:
        html = page.content()
    except Exception:  # noqa: BLE001 - diagnostics must never mask the real error
        html = ""
    try:
        url, title = page.url, page.title()
    except Exception:  # noqa: BLE001 - a detached frame must not mask the scrape error
        url, title = "", ""
    state = classify_page(url=url, title=title, html=html, status=status)
    if state.kind == "rate_limited":
        raise BrowserPageUnavailableError(
            f"Google rate-limited the request (HTTP {state.status}): {describe(state)}",
            kind=state.kind,
            url=url,
        )
    if state.kind == "http_error":
        raise BrowserPageUnavailableError(
            f"Google answered HTTP {state.status} instead of a place: {describe(state)}",
            kind=state.kind,
            url=url,
        )
    if state.kind == "blocked":
        raise BrowserPageUnavailableError(
            f"Google blocked this request: {describe(state)}", kind=state.kind, url=url
        )
    if state.kind == "consent":
        raise BrowserPageUnavailableError(
            f"Consent interstitial intercepted the request: {describe(state)}",
            kind=state.kind,
            url=url,
        )
    return state.kind


def _read_payload(page, timeout_ms: int) -> str | None:  # noqa: ANN001 - Playwright Page
    """Wait for the SPA to publish the state, then read it.

    The old code evaluated immediately after DOMContentLoaded, which races the page's own
    inline script assignment and is a sufficient explanation for "not found".
    """
    try:
        handle = page.wait_for_function(EXTRACT_APP_STATE_JS, timeout=timeout_ms)
        value = handle.json_value()
        if isinstance(value, str) and value:
            return value
    except Exception:  # noqa: BLE001 - fall through to a direct read
        pass
    found = page.evaluate(EXTRACT_APP_STATE_JS)
    return found if isinstance(found, str) and found else None


def extract_place_from_page(
    place_url: str,
    *,
    search_query: str = "",
    headless: bool = True,
    timeout_seconds: int = 60,
    attempts: int = DEFAULT_ATTEMPTS,
    lang: str = "en",
) -> PlaceEntry | None:
    """Navigate to a Google Maps place URL and parse APP_INITIALIZATION_STATE JSON.

    Returns None only when a genuine content page carried no parseable place payload.
    Consent/block pages raise ``BrowserPageUnavailableError`` so an empty result can never
    be mistaken for a scraping-layout change.
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise missing_package_error() from exc

    wait_ms = min(max(timeout_seconds, 1), 20) * 1000
    payload: str | None = None
    http_status: int | None = None

    with sync_playwright() as p:
        browser = launch_chromium(p.chromium, headless=headless)
        context = new_browser_context(browser, lang=lang)
        try:
            page = context.new_page()
            for attempt in range(max(1, attempts)):
                response = page.goto(
                    place_url, wait_until="domcontentloaded", timeout=timeout_seconds * 1000
                )
                http_status = getattr(response, "status", None) if response is not None else None
                _classify(page, http_status)
                payload = _read_payload(page, wait_ms)
                if payload:
                    break
                if attempt + 1 < max(1, attempts):
                    page.reload(wait_until="domcontentloaded", timeout=timeout_seconds * 1000)
        finally:
            context.close()
            browser.close()

    if not payload:
        return None
    return parse_place_json(payload, search_query=search_query, link=place_url)
