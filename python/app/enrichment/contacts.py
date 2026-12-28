"""Public business contact and social profile discovery."""

import re
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from app.enrichment.base import EnrichedField, VerificationStatus
from app.normalization.phone import normalize_phone
from app.normalization.url import canonicalize_url
from app.scraping.jobs.email_extractor import extract_emails_from_html

_EMAIL_FORMAT_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")

SOCIAL_DOMAINS: dict[str, tuple[str, ...]] = {
    "linkedin": ("linkedin.com",),
    "instagram": ("instagram.com",),
    "facebook": ("facebook.com", "fb.com"),
    "youtube": ("youtube.com", "youtu.be"),
}


def classify_email_format(email: str) -> VerificationStatus:
    """Return FORMAT_VALID or UNVERIFIED. Never claims deliverability from syntax alone."""
    cleaned = email.strip().lower()
    if _EMAIL_FORMAT_RE.fullmatch(cleaned):
        return VerificationStatus.FORMAT_VALID
    return VerificationStatus.UNVERIFIED


def discover_social_links(html: str, *, source_url: str) -> list[EnrichedField]:
    """Extract publicly linked LinkedIn, Instagram, Facebook, and YouTube URLs."""
    soup = BeautifulSoup(html, "html.parser")
    seen: set[tuple[str, str]] = set()
    fields: list[EnrichedField] = []

    for anchor in soup.find_all("a", href=True):
        href = str(anchor.get("href", "")).strip()
        canonical = canonicalize_url(href)
        if not canonical:
            continue
        host = urlparse(canonical).netloc.lower()
        for network, domains in SOCIAL_DOMAINS.items():
            if any(host == d or host.endswith(f".{d}") for d in domains):
                key = (network, canonical)
                if key not in seen:
                    seen.add(key)
                    fields.append(
                        EnrichedField(
                            field_name=f"social_{network}",
                            field_value=href,
                            normalized_value=canonical,
                            source_url=source_url,
                            source_type="website_crawl",
                            verification_status=VerificationStatus.DISCOVERED,
                            confidence=0.8,
                        )
                    )
                break
    return fields


def extract_public_contacts(
    html: str,
    *,
    source_url: str,
    default_region: str = "IN",
) -> list[EnrichedField]:
    """Discover publicly displayed business emails, phones, and social profiles."""
    fields: list[EnrichedField] = []
    seen_emails: set[str] = set()

    for email in extract_emails_from_html(html):
        if email in seen_emails:
            continue
        seen_emails.add(email)
        status = classify_email_format(email)
        fields.append(
            EnrichedField(
                field_name="email",
                field_value=email,
                normalized_value=email,
                source_url=source_url,
                source_type="website_crawl",
                verification_status=status,
                confidence=0.6 if status is VerificationStatus.FORMAT_VALID else 0.3,
                detail={"granular_status": status.value, "deliverability_verified": False},
            )
        )

    soup = BeautifulSoup(html, "html.parser")
    seen_phones: set[str] = set()
    for anchor in soup.select("a[href^='tel:']"):
        raw_phone = str(anchor.get("href", "")).removeprefix("tel:").strip()
        if not raw_phone or raw_phone in seen_phones:
            continue
        seen_phones.add(raw_phone)
        normalized = normalize_phone(raw_phone, default_region=default_region)
        status = (
            VerificationStatus.FORMAT_VALID if normalized else VerificationStatus.UNVERIFIED
        )
        fields.append(
            EnrichedField(
                field_name="phone",
                field_value=raw_phone,
                normalized_value=normalized,
                source_url=source_url,
                source_type="website_crawl",
                verification_status=status,
                confidence=0.65 if normalized else 0.3,
                detail={"granular_status": status.value},
            )
        )

    fields.extend(discover_social_links(html, source_url=source_url))
    return fields
