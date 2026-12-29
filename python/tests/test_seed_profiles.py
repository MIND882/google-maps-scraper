"""Tests for P11 default industry profiles and scoring-rule seeding.

Pure-logic tests (spec validity, classification content, scoring content, and the
upsert idempotency unit) run without a database. DB-backed integration tests are
guarded by ``POSTGRES_TEST_URL`` and skip automatically when no PostgreSQL is
reachable (e.g. in this sandbox), running instead in Docker/CI where Postgres exists.
"""

import os
import sys
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.classification.rules import evaluate_profile
from app.classification.service import build_business_context
from app.models.base import Base
from app.models.business import Business
from app.models.classification import (
    IndustryProfile,
    IndustryProfileRule,
)
from app.models.scoring import LeadScore
from app.scoring.engine import compute_lead_score
from app.seeding.defaults import (
    CategoryRule,
    ProfileSpec,
    iter_profile_specs,
    validate_profile_specs,
)
from app.seeding.seed_profiles import (
    ReprocessReport,
    _upsert_profile,
    main,
    reprocess_unclassified_businesses,
    seed_default_profiles,
)


def _build_profile_from_spec(spec: ProfileSpec) -> IndustryProfile:
    profile = IndustryProfile(
        id=uuid.uuid4(),
        workspace_id=None,
        name=spec.name,
        slug=spec.slug,
        version=spec.version,
    )
    rules: list[IndustryProfileRule] = []
    order = 0
    for cat in spec.categories:
        order += 1
        rules.append(
            IndustryProfileRule(
                id=uuid.uuid4(),
                profile_id=profile.id,
                rule_type="category_match",
                field_name="categories",
                operator="contains",
                value=cat.value,
                weight=cat.weight,
                sort_order=order,
                config={"sub_industry": cat.sub_industry} if cat.sub_industry else {},
            )
        )
    for kw in spec.keywords:
        order += 1
        rules.append(
            IndustryProfileRule(
                id=uuid.uuid4(),
                profile_id=profile.id,
                rule_type="keyword",
                field_name="searchable_text",
                operator="contains",
                value=kw.value,
                weight=kw.weight,
                sort_order=order,
                config={"sub_industry": kw.sub_industry} if kw.sub_industry else {},
            )
        )
    for factor, weight in spec.scoring_weights.items():
        order += 1
        rules.append(
            IndustryProfileRule(
                id=uuid.uuid4(),
                profile_id=profile.id,
                rule_type="scoring",
                field_name=factor,
                operator="weight",
                value=str(weight),
                weight=float(weight),
                sort_order=order,
                config={},
            )
        )
    profile.rules = rules
    return profile


def _classify(business: Business, profiles: list[IndustryProfile]) -> list[tuple[str, str | None]]:
    out: list[tuple[str, str | None]] = []
    for profile in profiles:
        rules = list(profile.rules)
        result = evaluate_profile(profile, rules, build_business_context(business))
        if result is not None:
            out.append((result.slug, result.sub_industry))
    return out


def test_profile_specs_are_valid_and_unique() -> None:
    specs = iter_profile_specs()
    assert len(specs) >= 10
    problems = validate_profile_specs(specs)
    assert problems == [], f"spec problems: {problems}"
    slugs = [s.slug for s in specs]
    assert len(slugs) == len(set(slugs)), "duplicate slugs present"


def test_seed_content_classifies_common_google_categories() -> None:
    profiles = [_build_profile_from_spec(s) for s in iter_profile_specs()]

    cases = [
        (["Loan agency"], "loans", "Loan & Mortgage"),
        (["Insurance agency"], "insurance", None),
        (["Real estate agency"], "real_estate", "Real Estate Agency"),
        (["Law firm"], "legal", "Law Firm"),
        (["HVAC contractor"], "home_services", "HVAC"),
        (["Car dealer"], "automotive", "Car Dealer"),
        (["Dentist"], "healthcare", "Dental"),
        (["Restaurant"], "restaurants", "Restaurant"),
        (["Marketing agency"], "marketing", "Marketing"),
        (["Gym"], "fitness", "Gym"),
        (["School"], "education", "School"),
        (["Beauty salon"], "beauty", "Beauty Salon"),
        (["Bakery"], "restaurants", None),
    ]
    for categories, expected_slug, expected_sub in cases:
        biz = Business(
            id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            canonical_name="Sample",
            normalized_name="sample",
            primary_category=categories[0],
            categories=list(categories),
        )
        matches = _classify(biz, profiles)
        slugs = {slug for slug, _ in matches}
        assert expected_slug in slugs, f"{categories} -> {slugs}"
        if expected_sub is not None:
            subs = {sub for _, sub in matches if _ == expected_slug}
            assert expected_sub in subs, f"{categories} sub-industries: {subs}"

    # A clearly non-matching business should not be assigned any profile.
    other = Business(
        id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        canonical_name="Generic Software Co",
        normalized_name="generic software co",
        primary_category="Software company",
        categories=["Software company"],
    )
    assert _classify(other, profiles) == []


def test_seed_content_scoring_weights_produce_0_to_100() -> None:
    full_context = {
        "canonical_name": "Acme Finance",
        "primary_category": "Loan agency",
        "city": "Mumbai",
        "phone_normalized": "+919820012345",
        "website_normalized": "https://acmefinance.in",
        "website_is_https": True,
        "email": "info@acmefinance.in",
        "email_verification_status": "domain_verified",
        "social_profiles": ["https://linkedin.com/company/acme"],
        "industry_confidence": 0.95,
        "target_cities": ["Mumbai"],
    }
    grades = {"A", "B", "C", "D"}
    for spec in iter_profile_specs():
        strong = compute_lead_score(full_context, weights=spec.scoring_weights)
        assert 0 <= float(strong.score) <= 100
        assert strong.grade in grades

        empty = compute_lead_score({}, weights=spec.scoring_weights)
        assert float(empty.score) == 0.0
        assert empty.grade == "D"


class _FakeSession:
    """Minimal session double for unit-testing the upsert idempotency path."""

    def __init__(self, existing: IndustryProfile | None) -> None:
        self.added: list[object] = []
        self.deleted: list[object] = []
        self._existing = existing
        self.flushed = 0

    def add(self, obj: object) -> None:
        self.added.append(obj)

    def delete(self, obj: object) -> None:
        self.deleted.append(obj)
        # Mimic the cascade-delete-orphan relationship: detach the rule from its
        # parent profile collection so the in-memory state matches real flush.
        parent = getattr(obj, "profile", None)
        if parent is not None and hasattr(parent, "rules"):
            try:
                parent.rules.remove(obj)
            except ValueError:
                pass

    def flush(self) -> None:
        self.flushed += 1

    def execute(self, _stmt: object):
        class _Result:
            def scalar_one_or_none(self) -> IndustryProfile | None:
                return self._e

        res = _Result()
        res._e = self._existing
        return res


def test_upsert_profile_creates_when_absent() -> None:
    spec = ProfileSpec(
        name="Loans",
        slug="loans",
        description="d",
        categories=(CategoryRule("loan", 1.0, "Loan"),),
    )
    session = _FakeSession(existing=None)
    profile, created = _upsert_profile(session, spec)
    assert created is True
    assert any(isinstance(o, IndustryProfile) for o in session.added)
    # 1 category rule + 7 scoring factors (from DEFAULT_WEIGHTS) are always attached.
    assert len([r for r in profile.rules if r.rule_type == "category_match"]) == 1
    assert len([r for r in profile.rules if r.rule_type == "scoring"]) == 7


def test_upsert_profile_updates_in_place_when_present() -> None:
    spec = ProfileSpec(
        name="Loans v2",
        slug="loans",
        description="updated",
        categories=(CategoryRule("mortgage", 1.0, "Mortgage"),),
    )
    existing = IndustryProfile(
        id=uuid.uuid4(),
        workspace_id=None,
        name="Old Loans",
        slug="loans",
        version=1,
    )
    existing.rules = [
        IndustryProfileRule(
            id=uuid.uuid4(),
            profile_id=existing.id,
            rule_type="category_match",
            field_name="categories",
            operator="contains",
            value="loan",
            weight=1.0,
            sort_order=1,
            config={},
        )
    ]
    session = _FakeSession(existing=existing)
    profile, created = _upsert_profile(session, spec)
    assert created is False
    assert profile is existing
    # No new IndustryProfile was created (idempotent: updated in place).
    assert not any(isinstance(o, IndustryProfile) for o in session.added)
    # Old rule was deleted and replaced with the new spec's rules.
    assert len(session.deleted) == 1
    assert existing.name == "Loans v2"
    assert len(existing.rules) == 1 + 7  # 1 new category + 7 scoring factors


class _RegistrySession:
    """Stateful in-memory double: keeps global profiles keyed by (slug, version).

    Enough of the Session API to exercise ``seed_default_profiles`` twice, which is
    how we verify repeat execution without a live PostgreSQL instance.
    """

    def __init__(self) -> None:
        self.registry: dict[tuple[str, int], IndustryProfile] = {}
        self.added: list[object] = []
        self.deleted: list[object] = []
        self.flushed = 0

    def add(self, obj: object) -> None:
        self.added.append(obj)
        if isinstance(obj, IndustryProfile) and obj.id is None:
            obj.id = uuid.uuid4()
        if isinstance(obj, IndustryProfile):
            self.registry[(obj.slug, obj.version)] = obj

    def delete(self, obj: object) -> None:
        self.deleted.append(obj)
        parent = getattr(obj, "profile", None)
        if parent is not None and hasattr(parent, "rules"):
            try:
                parent.rules.remove(obj)
            except ValueError:
                pass

    def flush(self) -> None:
        self.flushed += 1

    def execute(self, stmt: object):
        params = stmt.compile().params  # type: ignore[attr-defined]
        slug = next((v for k, v in params.items() if k.startswith("slug")), None)
        version = next((v for k, v in params.items() if k.startswith("version")), None)
        found = self.registry.get((slug, version))  # type: ignore[arg-type]

        class _Result:
            def scalar_one_or_none(self) -> IndustryProfile | None:
                return found

        return _Result()


def test_seed_default_profiles_repeat_execution_is_idempotent() -> None:
    session = _RegistrySession()
    first = seed_default_profiles(session)
    second = seed_default_profiles(session)

    specs = iter_profile_specs()
    assert first.profiles == len(specs)
    assert first.created == len(specs)
    assert first.updated == 0

    # Repeat run: nothing new created, everything refreshed in place.
    assert second.created == 0
    assert second.updated == len(specs)
    assert second.profiles == first.profiles
    assert second.rules == first.rules

    # One profile row per slug+version (no duplicates) and equal rule sets.
    assert len(session.registry) == len(specs)
    for slug_version, profile in session.registry.items():
        assert profile.workspace_id is None, f"{slug_version} must be global"
        assert profile.is_active is True, f"{slug_version} must be active"
        assert len(profile.rules) == next(
            len(s.categories) + len(s.keywords) + len(s.scoring_weights)
            for s in specs
            if (s.slug, s.version) == slug_version
        )
        # Rules are explainable: every classification rule names its source field.
        for rule in profile.rules:
            assert rule.rule_type in {
                "category_match",
                "keyword",
                "required_field",
                "scoring",
            }
            assert rule.field_name
            assert rule.operator


def test_seed_command_is_registered_as_console_script() -> None:
    """Requirement 5: seeding runs via a proper command, not manual SQL inserts."""
    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    text = pyproject.read_text(encoding="utf-8")
    assert "[project.scripts]" in text
    assert 'leadpulse-seed = "app.seeding.seed_profiles:main"' in text
    # The entry point module is importable and exposes the seed/reprocess API.
    module = sys.modules["app.seeding.seed_profiles"]
    assert callable(main)
    assert callable(module.seed_default_profiles)
    assert callable(module.reprocess_unclassified_businesses)


@pytest.mark.skipif(
    not os.environ.get("POSTGRES_TEST_URL"),
    reason="POSTGRES_TEST_URL not set; skipping DB-backed integration test",
)
def test_seed_idempotent_and_reprocess_on_real_db() -> None:
    engine = create_engine(os.environ["POSTGRES_TEST_URL"], future=True)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    try:
        with factory() as session:
            first = seed_default_profiles(session)
            session.commit()
            second = seed_default_profiles(session)
            session.commit()

            # Idempotent: same number of profiles, rules replaced not duplicated.
            profile_count = session.execute(
                select(IndustryProfile).where(IndustryProfile.workspace_id.is_(None))
            ).scalars().all()
            assert len(profile_count) == first.profiles == second.profiles

            total_rules = sum(len(p.rules) for p in profile_count)
            assert total_rules == second.rules

            # Insert an unclassified business and verify reprocess scores it.
            ws_id = uuid.uuid4()
            biz = Business(
                id=uuid.uuid4(),
                workspace_id=ws_id,
                canonical_name="Acme Loans Mumbai",
                normalized_name="acme loans mumbai",
                primary_category="Loan agency",
                categories=["Loan agency"],
                city="Mumbai",
                phone_normalized="+919820012345",
                website_normalized="https://acmeloans.in",
            )
            session.add(biz)
            session.commit()

            report = reprocess_unclassified_businesses(session)
            assert isinstance(report, ReprocessReport)
            assert report.classified >= 1
            assert report.scored >= 1

            score = session.execute(
                select(LeadScore).where(
                    LeadScore.business_id == biz.id, LeadScore.is_current.is_(True)
                )
            ).scalar_one_or_none()
            assert score is not None
            assert 0 <= float(score.score) <= 100
    finally:
        Base.metadata.drop_all(engine)
