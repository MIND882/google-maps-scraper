"""Fast-mode HTTPX Google Maps search job (mirrors Go gmaps/searchjob.go)."""

import httpx

from app.scraping.diagnostics import is_rate_limit_status
from app.scraping.errors import GoogleRateLimitedError
from app.scraping.grid import haversine_meters
from app.scraping.parsers.search_parser import parse_search_results
from app.scraping.schemas import PlaceEntry, ScrapeJobSpec


def build_search_params(
    spec: ScrapeJobSpec,
    *,
    lat: float | None = None,
    lon: float | None = None,
    viewport_w: int = 600,
    viewport_h: int = 800,
) -> dict[str, str]:
    target_lat = lat if lat is not None else (spec.lat or 0.0)
    target_lon = lon if lon is not None else (spec.lon or 0.0)
    pb = (
        f"!4m12!1m3!1d3826.902183192154!2d{target_lon:.4f}!3d{target_lat:.4f}"
        f"!2m3!1f0!2f0!3f0!3m2!1i{viewport_w}!2i{viewport_h}!4f{float(spec.zoom):.1f}"
        "!7i20!8i0!10b1!12m22!1m3!18b1!30b1!34e1!2m3!5m1!6e2!20e3!4b0!10b1!12b1"
        "!13b1!16b1!17m1!3e1!20m3!5e2!6b1!14b1!46m1!1b0!96b1!19m4!2m3!1i360!2i120!4i8"
    )
    return {
        "tbm": "map",
        "authuser": "0",
        "hl": spec.lang,
        "q": spec.keyword,
        "pb": pb,
    }


def filter_and_sort_by_radius(
    entries: list[PlaceEntry],
    *,
    center_lat: float,
    center_lon: float,
    radius_meters: float,
) -> list[PlaceEntry]:
    """Filter entries within radius_meters and sort ascending by distance."""
    with_dist: list[tuple[float, PlaceEntry]] = []
    for entry in entries:
        if entry.latitude == 0.0 and entry.longitude == 0.0:
            continue
        dist = haversine_meters(center_lat, center_lon, entry.latitude, entry.longitude)
        if dist <= radius_meters:
            with_dist.append((dist, entry))
    with_dist.sort(key=lambda pair: pair[0])
    return [entry for _, entry in with_dist]


def run_fast_search(
    spec: ScrapeJobSpec,
    *,
    client: httpx.Client | None = None,
    lat: float | None = None,
    lon: float | None = None,
) -> list[PlaceEntry]:
    """Execute a fast-mode Google Maps search via HTTPX."""
    params = build_search_params(spec, lat=lat, lon=lon)
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
        "Accept-Language": f"{spec.lang},en;q=0.9",
    }

    owns_client = client is None
    http_client = client or httpx.Client(timeout=30.0, follow_redirects=True)
    try:
        resp = http_client.get(
            "https://maps.google.com/search",
            params=params,
            headers=headers,
        )
        # Name throttling explicitly before the generic raise. Subclasses httpx
        # .HTTPStatusError, so existing handlers are unaffected. No retry is attempted.
        if is_rate_limit_status(resp.status_code):
            raise GoogleRateLimitedError(resp, keyword=spec.keyword)
        resp.raise_for_status()
        entries = parse_search_results(resp.content, search_query=spec.keyword)
    finally:
        if owns_client:
            http_client.close()

    center_lat = lat if lat is not None else spec.lat
    center_lon = lon if lon is not None else spec.lon
    if (
        spec.radius_meters is not None
        and center_lat is not None
        and center_lon is not None
    ):
        entries = filter_and_sort_by_radius(
            entries,
            center_lat=center_lat,
            center_lon=center_lon,
            radius_meters=spec.radius_meters,
        )
    return entries
