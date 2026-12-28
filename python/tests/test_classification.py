"""Tests for P6 industry classification rules and workspace override precedence."""

import uuid

from app.classification.rules import evaluate_profile
from app.classification.service import build_business_context, select_effective_profiles
from app.models.business import Business
from app.models.classification import IndustryProfile, IndustryProfileRule


def test_workspace_override_precedence_and_isolation() -> None:
    ws_a = uuid.uuid4()
    ws_b = uuid.uuid4()

    global_prof = IndustryProfile(
        id=uuid.uuid4(), workspace_id=None, name="Global Loans", slug="loans", version=1
    )
    ws_a_prof = IndustryProfile(
        id=uuid.uuid4(), workspace_id=ws_a, name="WS-A Loans", slug="loans", version=1
    )
    ws_b_prof = IndustryProfile(
        id=uuid.uuid4(), workspace_id=ws_b, name="WS-B Secret", slug="secret", version=1
    )
    global_prof.is_active = True
    ws_a_prof.is_active = True
    ws_b_prof.is_active = True

    effective_a = select_effective_profiles([global_prof, ws_a_prof, ws_b_prof], workspace_id=ws_a)
    assert [p.name for p in effective_a] == ["WS-A Loans"]

    effective_b = select_effective_profiles([global_prof, ws_a_prof, ws_b_prof], workspace_id=ws_b)
    assert [p.name for p in effective_b] == ["Global Loans", "WS-B Secret"]


def test_category_keyword_and_sub_industry_matching() -> None:
    profile = IndustryProfile(
        id=uuid.uuid4(),
        workspace_id=None,
        name="Financial Services",
        slug="financial",
        version=1,
    )
    rules = [
        IndustryProfileRule(
            id=uuid.uuid4(),
            profile_id=profile.id,
            rule_type="category_match",
            field_name="categories",
            operator="contains",
            value="loan",
            weight=0.6,
            config={"sub_industry": "Business Loans"},
            sort_order=1,
        ),
        IndustryProfileRule(
            id=uuid.uuid4(),
            profile_id=profile.id,
            rule_type="keyword",
            field_name="searchable_text",
            operator="contains",
            value="msme",
            weight=0.4,
            config={},
            sort_order=2,
        ),
    ]
    biz = Business(
        id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        canonical_name="Acme MSME Finance",
        normalized_name="acme msme finance",
        primary_category="Loan agency",
        categories=["Loan agency"],
    )
    ctx = build_business_context(biz)
    res = evaluate_profile(profile, rules, ctx)
    assert res is not None
    assert res.industry == "Financial Services"
    assert res.sub_industry == "Business Loans"
    assert res.confidence == 1.0
    assert len(res.matched_rules) == 2


def test_required_field_disqualifies_when_missing() -> None:
    profile = IndustryProfile(
        id=uuid.uuid4(), workspace_id=None, name="SaaS", slug="saas", version=1
    )
    rules = [
        IndustryProfileRule(
            id=uuid.uuid4(),
            profile_id=profile.id,
            rule_type="required_field",
            field_name="website_normalized",
            operator="exists",
            value="",
            weight=1.0,
            config={},
            sort_order=1,
        )
    ]
    biz = Business(
        id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        canonical_name="No Website Shop",
        normalized_name="no website shop",
        categories=["Software"],
    )
    assert evaluate_profile(profile, rules, build_business_context(biz)) is None


def test_unknown_business_returns_none() -> None:
    profile = IndustryProfile(
        id=uuid.uuid4(), workspace_id=None, name="Real Estate", slug="real-estate", version=1
    )
    rules = [
        IndustryProfileRule(
            id=uuid.uuid4(),
            profile_id=profile.id,
            rule_type="category_match",
            field_name="categories",
            operator="contains",
            value="real estate",
            weight=1.0,
            config={},
            sort_order=1,
        )
    ]
    biz = Business(
        id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        canonical_name="Corner Bakery",
        normalized_name="corner bakery",
        categories=["Bakery"],
    )
    assert evaluate_profile(profile, rules, build_business_context(biz)) is None
