"""Tests for P5 enrichment, SSRF safety, contact discovery, and verification."""

import uuid
from unittest.mock import MagicMock

import pytest

from app.enrichment.base import EnrichedField, VerificationStatus
from app.enrichment.contacts import classify_email_format, extract_public_contacts
from app.enrichment.service import EnrichmentService
from app.enrichment.website import (
    UnsafeURLError,
    extract_website_metadata,
    validate_public_url,
)


def test_validate_public_url_blocks_private_and_local() -> None:
    for bad in (
        "http://localhost:8000/admin",
        "http://127.0.0.1/secret",
        "http://10.0.0.1/internal",
        "http://169.254.169.254/latest/meta-data/",
        "file:///etc/passwd",
    ):
        with pytest.raises(UnsafeURLError):
            validate_public_url(bad, resolve_dns=False)

    assert validate_public_url("https://8.8.8.8/info", resolve_dns=False) == "https://8.8.8.8/info"


def test_extract_website_metadata() -> None:
    html = """
    <html>
      <head>
        <title>Acme Loans</title>
        <meta name="description" content="Business financing across India.">
      </head>
      <body>Welcome</body>
    </html>
    """
    meta = extract_website_metadata(
        html,
        requested_url="http://www.acmeloans.in",
        final_url="https://www.acmeloans.in/?utm_source=maps",
        status_code=200,
    )
    assert meta.title == "Acme Loans"
    assert meta.meta_description == "Business financing across India."
    assert meta.is_https is True
    assert meta.canonical_url == "https://acmeloans.in"
    assert meta.domain == "acmeloans.in"


def test_contact_and_social_discovery_and_verification_distinction() -> None:
    html = """
    <html><body>
      <a href="mailto:info@acmeloans.in">Email</a>
      <a href="tel:+919820012345">Call</a>
      <a href="https://www.linkedin.com/company/acmeloans">LinkedIn</a>
      <a href="https://instagram.com/acmeloans">IG</a>
    </body></html>
    """
    fields = extract_public_contacts(html, source_url="https://acmeloans.in")
    by_name = {f.field_name: f for f in fields}

    assert by_name["email"].normalized_value == "info@acmeloans.in"
    assert by_name["email"].verification_status is VerificationStatus.FORMAT_VALID
    assert by_name["email"].detail["deliverability_verified"] is False
    assert by_name["phone"].normalized_value == "+919820012345"
    assert by_name["social_linkedin"].normalized_value == "https://linkedin.com/company/acmeloans"
    assert by_name["social_instagram"].normalized_value == "https://instagram.com/acmeloans"
    assert classify_email_format("not-an-email") is VerificationStatus.UNVERIFIED


def test_enrichment_service_skips_duplicate_and_completes_run() -> None:
    session = MagicMock()
    session.execute.return_value.scalar_one_or_none.return_value = uuid.uuid4()

    svc = EnrichmentService(session)
    run = svc.start_run(
        workspace_id=uuid.uuid4(),
        business_id=uuid.uuid4(),
        provider="website_crawl",
    )
    saved = svc.save_fields(
        run=run,
        fields=[
            EnrichedField(
                field_name="email",
                field_value="info@acmeloans.in",
                verification_status=VerificationStatus.FORMAT_VALID,
            )
        ],
    )
    assert saved == []
    assert run.status == "completed"
    assert run.finished_at is not None


def test_enrichment_service_fail_run_records_error() -> None:
    session = MagicMock()
    svc = EnrichmentService(session)
    run = svc.start_run(
        workspace_id=uuid.uuid4(),
        business_id=uuid.uuid4(),
        provider="website_crawl",
    )
    svc.fail_run(run=run, error_message="timeout")
    assert run.status == "failed"
    assert run.error_message == "timeout"
    assert run.finished_at is not None
