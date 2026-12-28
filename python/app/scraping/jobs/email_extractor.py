"""Optional website email extractor (mirrors Go gmaps/emailjob.go)."""

import re
from urllib.parse import parse_qs, unquote, urlparse

import httpx
from bs4 import BeautifulSoup

EMAIL_REGEX = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
IGNORED_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".css", ".js")


def normalize_website_url(url: str) -> str:
    """Unwrap Google redirect URLs (/url?q=...) and normalize whitespace."""
    cleaned = url.strip()
    if not cleaned:
        return ""
    parsed = urlparse(cleaned)
    if "google." in parsed.netloc and parsed.path == "/url":
        qs = parse_qs(parsed.query)
        target = qs.get("q") or qs.get("url")
        if target and target[0]:
            return unquote(target[0]).strip()
    return cleaned


def extract_emails_from_html(html: str) -> list[str]:
    """Extract deduplicated emails from mailto: links first, then regex fallback."""
    seen: set[str] = set()
    emails: list[str] = []

    soup = BeautifulSoup(html, "html.parser")
    for anchor in soup.select("a[href^='mailto:']"):
        href = str(anchor.get("href", ""))
        candidate = href.removeprefix("mailto:").split("?", 1)[0].strip().lower()
        if _is_usable_email(candidate) and candidate not in seen:
            seen.add(candidate)
            emails.append(candidate)

    if not emails:
        for match in EMAIL_REGEX.findall(html):
            candidate = match.strip().lower()
            if _is_usable_email(candidate) and candidate not in seen:
                seen.add(candidate)
                emails.append(candidate)

    return emails


def fetch_website_emails(
    website_url: str,
    *,
    client: httpx.Client | None = None,
    timeout_seconds: float = 15.0,
) -> list[str]:
    """Fetch a business website and return extracted emails (empty list on error)."""
    target = normalize_website_url(website_url)
    if not target or not target.startswith(("http://", "https://")):
        return []

    owns_client = client is None
    http_client = client or httpx.Client(timeout=timeout_seconds, follow_redirects=True)
    try:
        resp = http_client.get(target)
        if resp.status_code >= 400:
            return []
        return extract_emails_from_html(resp.text)
    except httpx.HTTPError:
        return []
    finally:
        if owns_client:
            http_client.close()


def _is_usable_email(candidate: str) -> bool:
    if not candidate or "@" not in candidate:
        return False
    if any(candidate.endswith(ext) for ext in IGNORED_EXTENSIONS):
        return False
    return bool(EMAIL_REGEX.fullmatch(candidate))
