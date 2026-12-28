"""Website URL and domain canonicalization, stripping Google redirects & tracking."""

from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from app.scraping.jobs.email_extractor import normalize_website_url

TRACKING_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "gclid",
    "fbclid",
    "ref",
}


def canonicalize_url(raw_url: str | None) -> str | None:
    """Strip Google redirects, tracking params, fragments, and normalize scheme/host."""
    if not raw_url:
        return None
    unwrapped = normalize_website_url(raw_url)
    if not unwrapped:
        return None
    if "://" not in unwrapped:
        unwrapped = "https://" + unwrapped

    parsed = urlparse(unwrapped)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.netloc:
        return None

    host = parsed.netloc.lower()
    if host.startswith("www."):
        host = host[4:]

    path = parsed.path.rstrip("/")
    query_pairs = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in TRACKING_PARAMS
    ]
    query = urlencode(sorted(query_pairs))
    return urlunparse((scheme, host, path, "", query, ""))


def extract_domain(raw_url: str | None) -> str | None:
    """Return canonical lowercase domain without leading www."""
    canonical = canonicalize_url(raw_url)
    if not canonical:
        return None
    host = urlparse(canonical).netloc.lower()
    return host or None
