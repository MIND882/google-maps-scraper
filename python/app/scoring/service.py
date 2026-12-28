"""Workspace-scoped lead scoring persistence (current pointer + append-only history)."""

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.models.business import Business
from app.models.classification import IndustryProfile, IndustryProfileRule
from app.models.scoring import LeadScore, LeadScoreHistory
from app.scoring.engine import DEFAULT_WEIGHTS, LeadScoreResult, compute_lead_score


def build_scoring_context(
    business: Business,
    *,
    industry_confidence: float | None = None,
    enrichment: dict[str, Any] | None = None,
    target_cities: list[str] | None = None,
) -> dict[str, Any]:
    ctx: dict[str, Any] = {
        "canonical_name": business.canonical_name,
        "primary_category": business.primary_category,
        "city": business.city,
        "phone_normalized": business.phone_normalized,
        "website_normalized": business.website_normalized,
        "industry_confidence": industry_confidence,
        "target_cities": target_cities,
    }
    if enrichment:
        ctx.update(enrichment)
    return ctx


class LeadScoringService:
    """Computes and persists explainable 0–100 lead scores with full history."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def load_profile_weights(self, profile: IndustryProfile) -> dict[str, float]:
        rules = list(
            self.session.execute(
                select(IndustryProfileRule).where(
                    IndustryProfileRule.profile_id == profile.id,
                    IndustryProfileRule.rule_type == "scoring",
                )
            ).scalars()
        )
        if not rules:
            return dict(DEFAULT_WEIGHTS)
        weights: dict[str, float] = {}
        for rule in rules:
            if rule.field_name and rule.weight > 0:
                weights[rule.field_name] = float(rule.weight)
        return weights or dict(DEFAULT_WEIGHTS)

    def score_business(
        self,
        *,
        business: Business,
        profile: IndustryProfile,
        industry_confidence: float | None = None,
        enrichment: dict[str, Any] | None = None,
        target_cities: list[str] | None = None,
        weights_override: dict[str, float] | None = None,
    ) -> LeadScoreResult:
        """Score a business for a profile within its workspace and persist history."""
        if profile.workspace_id not in (None, business.workspace_id):
            raise ValueError("cannot score a business using another workspace's profile")

        weights = weights_override or self.load_profile_weights(profile)
        context = build_scoring_context(
            business,
            industry_confidence=industry_confidence,
            enrichment=enrichment,
            target_cities=target_cities,
        )
        result = compute_lead_score(
            context,
            weights=weights,
            profile_id=str(profile.id),
            rule_version=profile.version,
        )
        self._persist_score(
            workspace_id=business.workspace_id,
            business_id=business.id,
            profile_id=profile.id,
            result=result,
        )
        return result

    def _persist_score(
        self,
        *,
        workspace_id: uuid.UUID,
        business_id: uuid.UUID,
        profile_id: uuid.UUID,
        result: LeadScoreResult,
    ) -> None:
        now = datetime.now(UTC)
        factors_payload = result.to_factors_payload()

        # Demote any existing current pointer for (business_id, profile_id).
        self.session.execute(
            update(LeadScore)
            .where(
                LeadScore.workspace_id == workspace_id,
                LeadScore.business_id == business_id,
                LeadScore.profile_id == profile_id,
                LeadScore.is_current.is_(True),
            )
            .values(is_current=False)
        )

        self.session.add(
            LeadScore(
                workspace_id=workspace_id,
                business_id=business_id,
                profile_id=profile_id,
                score=result.score,
                grade=result.grade,
                rule_version=result.rule_version,
                factors=factors_payload,
                is_current=True,
                computed_at=now,
            )
        )

        # Append-only history row.
        self.session.add(
            LeadScoreHistory(
                workspace_id=workspace_id,
                business_id=business_id,
                profile_id=profile_id,
                score=result.score,
                grade=result.grade,
                factors=factors_payload,
                rule_version=result.rule_version,
                computed_at=now,
            )
        )
        self.session.flush()
