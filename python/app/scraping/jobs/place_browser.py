"""Playwright browser-based place detail extraction (mirrors Go gmaps/place.go)."""

from app.scraping.parsers.place_parser import parse_place_json
from app.scraping.schemas import PlaceEntry

EXTRACT_APP_STATE_JS = """
() => {
  if (!window.APP_INITIALIZATION_STATE || !window.APP_INITIALIZATION_STATE[3]) {
    return null;
  }
  const appState = window.APP_INITIALIZATION_STATE[3];
  for (let i = 5; i < appState.length; i++) {
    const val = appState[i];
    if (typeof val === 'string' && val.startsWith(")]}'")) {
      return val;
    }
  }
  return null;
}
"""


def extract_place_from_page(
    place_url: str,
    *,
    search_query: str = "",
    headless: bool = True,
    timeout_seconds: int = 60,
) -> PlaceEntry | None:
    """Navigate to a Google Maps place URL and parse APP_INITIALIZATION_STATE JSON."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError(
            "Playwright is not installed. Install with: pip install '.[scraping]'"
        ) from exc

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        try:
            page = browser.new_page()
            page.goto(place_url, wait_until="domcontentloaded", timeout=timeout_seconds * 1000)
            raw_state = page.evaluate(EXTRACT_APP_STATE_JS)
            if not isinstance(raw_state, str) or not raw_state:
                return None
            return parse_place_json(raw_state, search_query=search_query, link=place_url)
        finally:
            browser.close()
