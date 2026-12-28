"""P9 tests: retention policy defaults and end-to-end pure-Python pipeline flow."""

import uuid
from datetime import UTC, datetime

from app.classification.rules import evaluate_profile
from app.classification.service import build_business_context
from app.deduplication.identity import extract_identity_candidates
from app.enrichment.contacts import extract_public_contacts
from app.enrichment.website import extract_website_metadata
from app.ingestion.hashing import compute_payload_hash
from app.ingestion.sanitize import sanitize_json
from app.models.business import Business
from app.models.classification import IndustryProfile, IndustryProfileRule
from app.models.raw import DataRetentionPolicy
from app.normalization.business import normalize_entry
from app.retention.service import evaluate_retention_policy
from app.scoring.engine import compute_lead_score
from app.scoring.service import build_scoring_context
from app.scraping.schemas import Address, PlaceEntry


def test_retention_defaults_to_indefinite_for_raw_observations() -> None:
    assert evaluate_retention_policy(None).should_act is False

    indefinite = DataRetentionPolicy(
        workspace_id=uuid.uuid4(),
        data_type="raw_observations",
        retain_days=None,
        action="delete",
    )
    decision = evaluate_retention_policy(indefinite)
    assert decision.should_act is False
    assert decision.action == "retain"


def test_retention_computes_cutoff_when_configured() -> None:
    now = datetime(2026, 12, 28, tzinfo=UTC)
    policy = DataRetentionPolicy(
        workspace_id=uuid.uuid4(),
        data_type="raw_observations",
        retain_days=90,
        action="archive",
    )
    decision = evaluate_retention_policy(policy, now=now)
    assert decision.should_act is True
    assert decision.action == "archive"
    assert decision.cutoff is not None
    assert (now - decision.cutoff).days == 90


def test_end_to_end_pipeline_preserves_raw_and_produces_explainable_score() -> None:
    ws_id = uuid.uuid4()
    entry = PlaceEntry(
        title="Acme MSME\x00 Loans",
        category="Loan agency",
        categories=["Loan agency"],
        phone="+91 98200 12345",
        web_site="https://www.acmeloans.in/?utm_source=maps",
        place_id="ChIJACME99",
        latitude=19.076,
        longitude=72.877,
        complete_address=Address(city="Mumbai", country="India"),
    )
    raw = entry.to_raw_payload()
    sanitized, was_sanitized = sanitize_json(raw)
    assert was_sanitized is True
    payload_hash = compute_payload_hash(sanitized)
    assert len(payload_hash) == 64

    clean_entry = PlaceEntry.model_validate(sanitized)
    norm = normalize_entry(clean_entry)
    assert norm.phone_normalized == "+919820012345"
    assert norm.website_normalized == "https://acmeloans.in"

    idents = extract_identity_candidates(norm)
    assert idents[0].identity_type == "place_id"

    html = """
    <html><head><title>Acme Loans</title></head><body>
      <a href="mailto:hello@acmeloans.in">Email</a>
      <a href="https://linkedin.com/company/acmeloans">LinkedIn</a>
    </body></html>
    """
    meta = extract_website_metadata(
        html,
        requested_url="https://acmeloans.in",
        final_url="https://acmeloans.in",
        status_code=200,
    )
    contacts = extract_public_contacts(html, source_url=meta.final_url)
    emails = [c.normalized_value for c in contacts if c.field_name == "email"]
    socials = [c.normalized_value for c in contacts if c.field_name.startswith("social_")]

    biz = Business(
        id=uuid.uuid4(),
        workspace_id=ws_id,
        canonical_name=norm.canonical_name,
        normalized_name=norm.normalized_name,
        primary_category=norm.primary_category,
        categories=norm.categories,
        city=norm.city,
        phone_normalized=norm.phone_normalized,
        website_normalized=norm.website_normalized,
    )
    profile = IndustryProfile(
        id=uuid.uuid4(), workspace_id=ws_id, name="Loans", slug="loans", version=1
    )
    rule = IndustryProfileRule(
        id=uuid.uuid4(),
        profile_id=profile.id,
        rule_type="category_match",
        field_name="categories",
        operator="contains",
        value="loan",
        weight=1.0,
        config={"sub_industry": "MSME Loans"},
        sort_order=1,
    )
    classification = evaluate_profile(profile, [rule], build_business_context(biz))
    assert classification is not None
    assert classification.sub_industry == "MSME Loans"

    score_ctx = build_scoring_context(
        biz,
        industry_confidence=classification.confidence,
        enrichment={
            "email": emails[0],
            "email_verification_status": "format_valid",
            "website_is_https": meta.is_https,
            "social_profiles": socials,
        },
        target_cities=["Mumbai"],
    )
    score = compute_lead_score(score_ctx, profile_id=str(profile.id), rule_version=profile.version)
    assert score.score >= 85
    assert score.grade == "A"
    assert score.band == "High"
    assert "raw_payload" not in score.to_factors_payload()
