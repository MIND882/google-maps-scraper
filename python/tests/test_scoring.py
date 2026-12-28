"""Tests for P7 explainable 0–100 lead-priority scoring engine."""

import uuid
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from app.models.business import Business
from app.models.classification import IndustryProfile
from app.scoring.engine import DISCLAIMER, compute_lead_score
from app.scoring.service import LeadScoringService


def test_complete_strong_lead_scores_high_and_explainable() -> None:
    ctx = {
        "canonical_name": "Acme Finance",
        "primary_category": "Loan agency",
        "city": "Mumbai",
        "phone_normalized": "+919820012345",
        "website_normalized": "https://acmefinance.in",
        "website_is_https": True,
        "email": "info@acmefinance.in",
        "email_verification_status": "domain_verified",
        "social_profiles": ["https://linkedin.com/company/acmefinance", "https://x.com/acme"],
        "industry_confidence": 0.95,
        "target_cities": ["Mumbai", "Pune"],
    }
    res = compute_lead_score(ctx)
    assert Decimal("90.00") <= res.score <= Decimal("100.00")
    assert res.grade == "A"
    assert res.band == "High"
    assert len(res.positive_signals) >= 5
    assert res.to_factors_payload()["disclaimer"] == DISCLAIMER


def test_missing_data_is_unknown_not_negative() -> None:
    ctx = {
        "canonical_name": "Phone Only Shop",
        "primary_category": "Cafe",
        "city": "Mumbai",
        "phone_normalized": "+919820012345",
        "website_normalized": None,
    }
    res = compute_lead_score(ctx)
    assert res.score > Decimal("50.00")
    assert any("website" in m for m in res.missing_information)
    assert any("email" in m for m in res.missing_information)


def test_scoring_is_deterministic_for_identical_inputs() -> None:
    ctx = {"canonical_name": "Acme", "phone_normalized": "+919820012345"}
    assert compute_lead_score(ctx).score == compute_lead_score(ctx).score


def test_all_unknown_returns_zero_without_error() -> None:
    res = compute_lead_score({}, weights={"email_availability": 10.0, "website_quality": 10.0})
    assert res.score == Decimal("0.00")
    assert res.grade == "D"
    assert res.band == "Low"


def test_scoring_service_blocks_cross_workspace_profile() -> None:
    session = MagicMock()
    biz = Business(id=uuid.uuid4(), workspace_id=uuid.uuid4(), canonical_name="Acme")
    other_profile = IndustryProfile(
        id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        name="Other WS",
        slug="other",
        version=1,
    )
    with pytest.raises(ValueError, match="another workspace"):
        LeadScoringService(session).score_business(business=biz, profile=other_profile)


def test_scoring_service_persists_current_and_history() -> None:
    session = MagicMock()
    ws_id = uuid.uuid4()
    biz = Business(
        id=uuid.uuid4(),
        workspace_id=ws_id,
        canonical_name="Acme",
        phone_normalized="+919820012345",
    )
    profile = IndustryProfile(
        id=uuid.uuid4(),
        workspace_id=ws_id,
        name="Loans",
        slug="loans",
        version=1,
    )
    svc = LeadScoringService(session)
    res = svc.score_business(
        business=biz,
        profile=profile,
        weights_override={"phone_availability": 100.0},
    )
    assert res.score == Decimal("100.00")
    assert session.execute.called
    # Both LeadScore and LeadScoreHistory added.
    assert session.add.call_count == 2
    assert session.flush.called
