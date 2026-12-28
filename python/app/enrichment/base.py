"""Shared protocols and dataclasses for enrichment providers."""

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class VerificationStatus(StrEnum):
    """Granular verification states for discovered contact data."""

    DISCOVERED = "discovered"
    FORMAT_VALID = "format_valid"
    DOMAIN_VERIFIED = "domain_verified"
    MAILBOX_VERIFIED = "mailbox_verified"
    UNVERIFIED = "unverified"


def to_db_verification_status(status: VerificationStatus) -> str:
    """Map granular verification status to the approved DB CHECK constraint."""
    if status in (VerificationStatus.DOMAIN_VERIFIED, VerificationStatus.MAILBOX_VERIFIED):
        return "verified"
    return "unverified"


@dataclass(slots=True)
class EnrichedField:
    """A single discovered or derived attribute with provenance."""

    field_name: str
    field_value: str
    normalized_value: str | None = None
    source_url: str | None = None
    source_type: str = "website_crawl"
    verification_status: VerificationStatus = VerificationStatus.UNVERIFIED
    confidence: float = 0.5
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class EnrichmentOutput:
    """Result returned by an enricher execution."""

    provider: str
    fields: list[EnrichedField] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    error_message: str | None = None
