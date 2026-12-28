"""Workspace-aware industry classification service."""

import uuid
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.classification.rules import ClassificationResult, evaluate_profile
from app.models.business import Business
from app.models.classification import (
    BusinessIndustryAssignment,
    IndustryProfile,
    IndustryProfileRule,
)


def build_business_context(
    business: Business,
    *,
    enrichment_fields: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Assemble deterministic context dictionary for rule evaluation."""
    categories = list(business.categories or [])
    if business.primary_category and business.primary_category not in categories:
        categories.insert(0, business.primary_category)

    text_parts = [business.canonical_name, business.normalized_name, *categories]
    if enrichment_fields:
        text_parts.extend(str(v) for v in enrichment_fields.values() if v)

    ctx: dict[str, Any] = {
        "canonical_name": business.canonical_name,
        "normalized_name": business.normalized_name,
        "primary_category": business.primary_category or "",
        "categories": categories,
        "city": business.city or "",
        "website_normalized": business.website_normalized or "",
        "phone_normalized": business.phone_normalized or "",
        "searchable_text": " ".join(p for p in text_parts if p),
    }
    if enrichment_fields:
        for k, v in enrichment_fields.items():
            ctx.setdefault(k, v)
    return ctx


def select_effective_profiles(
    profiles: list[IndustryProfile],
    *,
    workspace_id: uuid.UUID,
) -> list[IndustryProfile]:
    """Select active profiles visible to ``workspace_id``.

    Workspace-specific profiles override global profiles (``workspace_id IS NULL``)
    that share the same ``slug``. Profiles from other workspaces are excluded.
    """
    by_slug: dict[str, IndustryProfile] = {}
    for profile in profiles:
        if not profile.is_active:
            continue
        if profile.workspace_id not in (None, workspace_id):
            continue
        existing = by_slug.get(profile.slug)
        if existing is None:
            by_slug[profile.slug] = profile
        elif profile.workspace_id == workspace_id and existing.workspace_id is None:
            by_slug[profile.slug] = profile
        elif profile.workspace_id == existing.workspace_id and profile.version > existing.version:
            by_slug[profile.slug] = profile
    return sorted(by_slug.values(), key=lambda p: (p.slug, p.version))


class IndustryClassificationService:
    """Classifies businesses against global and workspace-scoped industry profiles."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def classify_business(
        self,
        *,
        business: Business,
        enrichment_fields: dict[str, str] | None = None,
        min_confidence: float = 0.0,
        persist: bool = True,
    ) -> list[ClassificationResult]:
        """Classify a business using effective profiles for its workspace."""
        profiles = list(
            self.session.execute(
                select(IndustryProfile).where(
                    IndustryProfile.is_active.is_(True),
                    or_(
                        IndustryProfile.workspace_id.is_(None),
                        IndustryProfile.workspace_id == business.workspace_id,
                    ),
                )
            ).scalars()
        )
        effective = select_effective_profiles(profiles, workspace_id=business.workspace_id)
        context = build_business_context(business, enrichment_fields=enrichment_fields)

        results: list[ClassificationResult] = []
        for profile in effective:
            rules = list(
                self.session.execute(
                    select(IndustryProfileRule)
                    .where(IndustryProfileRule.profile_id == profile.id)
                    .order_by(IndustryProfileRule.sort_order.asc())
                ).scalars()
            )
            outcome = evaluate_profile(profile, rules, context)
            if outcome is not None and outcome.confidence >= min_confidence:
                results.append(outcome)
                if persist:
                    self._upsert_assignment(
                        business_id=business.id,
                        profile_id=profile.id,
                        confidence=outcome.confidence,
                    )

        results.sort(key=lambda r: (-r.confidence, r.slug))
        if persist:
            self.session.flush()
        return results

    def _upsert_assignment(
        self,
        *,
        business_id: uuid.UUID,
        profile_id: uuid.UUID,
        confidence: float,
    ) -> None:
        existing = self.session.execute(
            select(BusinessIndustryAssignment).where(
                BusinessIndustryAssignment.business_id == business_id,
                BusinessIndustryAssignment.profile_id == profile_id,
            )
        ).scalar_one_or_none()
        if existing is not None:
            # Do not overwrite manual assignments during auto-reclassification.
            if existing.assigned_by == "auto":
                existing.confidence = confidence
        else:
            self.session.add(
                BusinessIndustryAssignment(
                    business_id=business_id,
                    profile_id=profile_id,
                    confidence=confidence,
                    assigned_by="auto",
                )
            )
