"""Safe public website fetcher and metadata extractor with SSRF protection."""

import ipaddress
import socket
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from app.normalization.url import canonicalize_url, extract_domain

MAX_RESPONSE_BYTES = 2 * 1024 * 1024  # 2 MiB
MAX_REDIRECTS = 3
DEFAULT_TIMEOUT_SECONDS = 15.0

BLOCKED_HOSTNAMES = {"localhost", "localhost.localdomain", "metadata.google.internal"}


class UnsafeURLError(ValueError):
    """Raised when a URL targets a blocked scheme, hostname, or non-public IP."""


@dataclass(slots=True)
class WebsiteMetadata:
    requested_url: str
    final_url: str
    canonical_url: str | None
    domain: str | None
    status_code: int
    is_https: bool
    title: str
    meta_description: str
    html: str = ""


def _is_public_ip(ip_text: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_text)
    except ValueError:
        return False
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_public_url(url: str, *, resolve_dns: bool = True) -> str:
    """Validate that ``url`` is HTTP(S) and does not resolve to private/reserved IPs."""
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in {"http", "https"}:
        raise UnsafeURLError(f"disallowed URL scheme: {parsed.scheme!r}")
    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        raise UnsafeURLError("URL is missing a hostname")
    if hostname in BLOCKED_HOSTNAMES or hostname.endswith(".local"):
        raise UnsafeURLError(f"blocked internal hostname: {hostname!r}")

    # Direct IP literal check.
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        pass
    else:
        if not _is_public_ip(hostname):
            raise UnsafeURLError(f"blocked non-public IP address: {hostname}")
        return cleaned

    if resolve_dns:
        try:
            infos = socket.getaddrinfo(hostname, parsed.port or 80, proto=socket.IPPROTO_TCP)
        except socket.gaierror as exc:
            raise UnsafeURLError(f"DNS resolution failed for {hostname!r}") from exc
        for info in infos:
            addr = str(info[4][0])
            if not _is_public_ip(addr):
                raise UnsafeURLError(f"hostname {hostname!r} resolved to non-public IP {addr}")

    return cleaned


def extract_website_metadata(
    html: str,
    *,
    requested_url: str,
    final_url: str,
    status_code: int,
) -> WebsiteMetadata:
    """Extract page title, meta description, HTTPS flag, and canonical URL."""
    soup = BeautifulSoup(html, "html.parser")
    title = soup.title.string.strip() if soup.title and soup.title.string else ""
    desc_tag = soup.find("meta", attrs={"name": "description"})
    meta_description = ""
    if desc_tag is not None:
        content = desc_tag.get("content")
        if isinstance(content, str):
            meta_description = content.strip()

    parsed_final = urlparse(final_url)
    return WebsiteMetadata(
        requested_url=requested_url,
        final_url=final_url,
        canonical_url=canonicalize_url(final_url),
        domain=extract_domain(final_url),
        status_code=status_code,
        is_https=parsed_final.scheme.lower() == "https",
        title=title,
        meta_description=meta_description,
        html=html,
    )


def enrich_website(
    url: str,
    *,
    client: httpx.Client | None = None,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    resolve_dns: bool = True,
) -> WebsiteMetadata:
    """Fetch a public website safely with redirect validation and response size cap."""
    current_url = validate_public_url(url, resolve_dns=resolve_dns)
    owns_client = client is None
    http_client = client or httpx.Client(timeout=timeout_seconds, follow_redirects=False)
    try:
        for _ in range(MAX_REDIRECTS + 1):
            resp = http_client.get(current_url, headers={"User-Agent": "LeadIntelligenceBot/1.0"})
            if resp.status_code in {301, 302, 303, 307, 308}:
                location = resp.headers.get("location")
                if not location:
                    break
                next_url = urljoin(current_url, location)
                current_url = validate_public_url(next_url, resolve_dns=resolve_dns)
                continue

            body = resp.content[:MAX_RESPONSE_BYTES].decode(resp.encoding or "utf-8", "replace")
            return extract_website_metadata(
                body,
                requested_url=url,
                final_url=current_url,
                status_code=resp.status_code,
            )
        raise UnsafeURLError("too many redirects")
    finally:
        if owns_client:
            http_client.close()
