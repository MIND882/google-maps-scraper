"""Idempotent seed command for default industry profiles and scoring rules.

Run against a live database:

    python -m app.seeding.seed_profiles

This seeds global (workspace_id=NULL) active IndustryProfiles together with their
explainable classification rules and scoring-factor weights, then reprocesses any
existing unclassified businesses so they receive current lead scores. It is safe
to run repeatedly: existing profiles are updated in place and never duplicated.
"""

import sys
import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.classification.service import IndustryClassificationService
from app.core.db import get_session_factory
from app.core.logging import get_logger
from app.models.business import Business
from app.models.classification import (
    BusinessIndustryAssignment,
    IndustryProfile,
    IndustryProfileRule,
)
from app.models.scoring import LeadScore
from app.scoring.service import LeadScoringService
from app.seeding.defaults import iter_profile_specs

logger = get_logger("app.seeding.seed_profiles")


@dataclass(slots=True)
class SeedReport:
    created: int = 0
    updated: int = 0
    profiles: int = 0
    rules: int = 0

    def to_dict(self) -> dict[str, int]:
        return {
            "created": self.created,
            "updated": self.updated,
            "profiles": self.profiles,
            "rules": self.rules,
        }


@dataclass(slots=True)
class ReprocessReport:
    classified: int = 0
    scored: int = 0
    skipped: int = 0
    failed: int = 0

    def to_dict(self) -> dict[str, int]:
        return {
            "classified": self.classified,
            "scored": self.scored,
            "skipped": self.skipped,
            "failed": self.failed,
        }


def _find_existing_profile(
    session: Session, slug: str, version: int
) -> IndustryProfile | None:
    """Look up the global profile with the same slug/version (idempotency key)."""
    return session.execute(
        select(IndustryProfile).where(
            IndustryProfile.workspace_id.is_(None),
            IndustryProfile.slug == slug,
            IndustryProfile.version == version,
        )
    ).scalar_one_or_none()


def _upsert_profile(session: Session, spec) -> tuple[IndustryProfile, bool]:
    """Insert or update-in-place a single global profile and its rules.

    Returns ``(profile, created)``. Idempotent: a re-run replaces the profile's
    rules and refreshes its descriptive fields without creating a duplicate row.
    """
    existing = _find_existing_profile(session, spec.slug, spec.version)

    if existing is None:
        profile = IndustryProfile(
            workspace_id=None,
            name=spec.name,
            slug=spec.slug,
            description=spec.description,
            is_active=True,
            version=spec.version,
        )
        session.add(profile)
        session.flush()
        created = True
    else:
        existing.name = spec.name
        existing.description = spec.description
        existing.is_active = True
        profile = existing
        # Drop existing rules so the profile is rebuilt from the current spec.
        for rule in list(profile.rules):
            session.delete(rule)
        created = False

    sort_order = 0
    for cat in spec.categories:
        sort_order += 1
        profile.rules.append(
            IndustryProfileRule(
                profile_id=profile.id,
                rule_type="category_match",
                field_name="categories",
                operator="contains",
                value=cat.value,
                weight=cat.weight,
                sort_order=sort_order,
                config={"sub_industry": cat.sub_industry} if cat.sub_industry else {},
            )
        )
    for kw in spec.keywords:
        sort_order += 1
        profile.rules.append(
            IndustryProfileRule(
                profile_id=profile.id,
                rule_type="keyword",
                field_name="searchable_text",
                operator="contains",
                value=kw.value,
                weight=kw.weight,
                sort_order=sort_order,
                config={"sub_industry": kw.sub_industry} if kw.sub_industry else {},
            )
        )
    # Transparent scoring-factor weights (rule_type='scoring').
    for factor_name, weight in spec.scoring_weights.items():
        sort_order += 1
        profile.rules.append(
            IndustryProfileRule(
                profile_id=profile.id,
                rule_type="scoring",
                field_name=factor_name,
                operator="weight",
                value=str(weight),
                weight=float(weight),
                sort_order=sort_order,
                config={},
            )
        )

    return profile, created


def seed_default_profiles(session: Session) -> SeedReport:
    """Seed all global default profiles and rules (idempotent)."""
    report = SeedReport()
    for spec in iter_profile_specs():
        _, created = _upsert_profile(session, spec)
        report.created += 1 if created else 0
        report.updated += 0 if created else 1
        report.profiles += 1
        report.rules += len(spec.categories) + len(spec.keywords) + len(spec.scoring_weights)
    session.flush()
    logger.info("default_profiles_seeded", **report.to_dict())
    return report


def _score_business(
    session: Session,
    scorer: LeadScoringService,
    business: Business,
    profile_id: uuid.UUID,
    confidence: float,
) -> bool:
    profile = session.get(IndustryProfile, profile_id)
    if profile is None:
        return False
    scorer.score_business(
        business=business,
        profile=profile,
        industry_confidence=confidence,
    )
    return True


def reprocess_unclassified_businesses(
    session: Session,
    *,
    classify_limit: int = 1000,
) -> ReprocessReport:
    """Classify unclassified businesses and generate current lead scores.

    Steps (all idempotent):
      1. Classify every active business that has no industry assignment yet.
      2. Score every assigned business that lacks a current lead score.

    Existing raw observations and business records are preserved; only missing
    assignments/scores are created. Per-business failures are isolated.
    """
    report = ReprocessReport()
    classifier = IndustryClassificationService(session)
    scorer = LeadScoringService(session)

    assigned_business_ids = select(BusinessIndustryAssignment.business_id)

    # Step 1: classify businesses that are not yet assigned to any profile.
    unclassified = session.execute(
        select(Business)
        .where(
            Business.id.not_in(assigned_business_ids),
            Business.deleted_at.is_(None),
        )
        .limit(classify_limit)
    ).scalars()

    for business in unclassified:
        try:
            results = classifier.classify_business(business=business, persist=True)
            if not results:
                report.skipped += 1
                continue
            report.classified += 1
            for outcome in results:
                if _score_business(
                    session,
                    scorer,
                    business,
                    uuid.UUID(outcome.profile_id),
                    outcome.confidence,
                ):
                    report.scored += 1
        except Exception as exc:  # noqa: BLE001 - isolate per-business failures
            session.rollback()
            report.failed += 1
            logger.warning(
                "reprocess_classify_failed",
                business_id=str(business.id),
                error=str(exc),
            )
    session.flush()

    # Step 2: score any assigned business missing a current lead score.
    scored_business_ids = select(LeadScore.business_id).where(
        LeadScore.is_current.is_(True)
    )
    needs_scoring = session.execute(
        select(Business)
        .where(
            Business.id.in_(assigned_business_ids),
            Business.id.not_in(scored_business_ids),
            Business.deleted_at.is_(None),
        )
        .limit(classify_limit)
    ).scalars()

    for business in needs_scoring:
        try:
            assignments = session.execute(
                select(BusinessIndustryAssignment).where(
                    BusinessIndustryAssignment.business_id == business.id
                )
            ).scalars()
            for assignment in assignments:
                if _score_business(
                    session,
                    scorer,
                    business,
                    assignment.profile_id,
                    assignment.confidence,
                ):
                    report.scored += 1
        except Exception as exc:  # noqa: BLE001 - isolate per-business failures
            session.rollback()
            report.failed += 1
            logger.warning(
                "reprocess_score_failed",
                business_id=str(business.id),
                error=str(exc),
            )

    session.commit()
    logger.info("unclassified_businesses_reprocessed", **report.to_dict())
    return report


def main() -> int:
    """Console entry point: seed defaults and reprocess existing businesses."""
    session = get_session_factory()()
    try:
        seed_report = seed_default_profiles(session)
        session.commit()
        reprocess_report = reprocess_unclassified_businesses(session)
        print("Seed report:", seed_report.to_dict())
        print("Reprocess report:", reprocess_report.to_dict())
        return 0
    except Exception as exc:  # noqa: BLE001
        session.rollback()
        logger.error("seed_command_failed", error=str(exc))
        print(f"Seed failed: {exc}", file=sys.stderr)
        return 1
    finally:
        session.close()


if __name__ == "__main__":
    raise SystemExit(main())
