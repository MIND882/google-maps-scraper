"""Playwright browser-based Google Maps search (mirrors Go gmaps/job.go).

Playwright is an optional runtime dependency (``pip install ".[scraping]"``).
"""

from urllib.parse import quote_plus

from app.scraping.schemas import ScrapeJobSpec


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


def discover_place_links(
    spec: ScrapeJobSpec,
    *,
    lat: float | None = None,
    lon: float | None = None,
    headless: bool = True,
) -> list[str]:
    """Open Google Maps search in Chromium, scroll up to max_depth, and collect place URLs."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError(
            "Playwright is not installed. Install with: pip install '.[scraping]'"
        ) from exc

    url = build_maps_search_url(spec, lat=lat, lon=lon)
    seen: set[str] = set()
    links: list[str] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        try:
            page = browser.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=spec.timeout_seconds * 1000)

            for _ in range(spec.max_depth):
                anchors = page.locator("div[role=feed] div[jsaction] > a")
                count = anchors.count()
                for idx in range(count):
                    href = anchors.nth(idx).get_attribute("href")
                    if href and "/maps/place/" in href and href not in seen:
                        seen.add(href)
                        links.append(href)
                feed = page.locator("div[role=feed]")
                if feed.count() == 0:
                    break
                feed.evaluate("el => el.scrollBy(0, el.scrollHeight)")
                page.wait_for_timeout(1200)
        finally:
            browser.close()

    return links
