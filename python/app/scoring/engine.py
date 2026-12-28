"""Deterministic 0–100 lead-priority scoring engine (unknown != negative).

This score indicates outreach/prospect priority ONLY. It does NOT represent
creditworthiness, financial health, or guaranteed conversion probability.
"""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

DISCLAIMER = (
    "Lead-priority score only; not creditworthiness, financial health, or conversion probability."
)

DEFAULT_WEIGHTS: dict[str, float] = {
    "industry_fit": 25.0,
    "profile_completeness": 15.0,
    "phone_availability": 15.0,
    "email_availability": 15.0,
    "website_quality": 15.0,
    "social_presence": 5.0,
    "location_fit": 10.0,
}


@dataclass(frozen=True, slots=True)
class ScoringFactorConfig:
    name: str
    weight: float


@dataclass(frozen=True, slots=True)
class FactorResult:
    name: str
    weight: float
    raw_value: float | None  # 0.0–1.0, or None when unknown/missing
    status: str  # "scored" | "unknown"
    reason: str


@dataclass(slots=True)
class LeadScoreResult:
    score: Decimal
    grade: str  # A | B | C | D (matches DB CHECK constraint)
    band: str  # High | Medium | Low
    profile_id: str | None
    rule_version: int
    factors: list[FactorResult] = field(default_factory=list)
    positive_signals: list[str] = field(default_factory=list)
    missing_information: list[str] = field(default_factory=list)
    computed_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def to_factors_payload(self) -> dict[str, Any]:
        return {
            "disclaimer": DISCLAIMER,
            "band": self.band,
            "positive_signals": self.positive_signals,
            "missing_information": self.missing_information,
            "factors": [
                {
                    "name": f.name,
                    "weight": f.weight,
                    "raw_value": f.raw_value,
                    "status": f.status,
                    "reason": f.reason,
                }
                for f in self.factors
            ],
        }


def score_to_grade(score: Decimal) -> str:
    if score >= Decimal("80"):
        return "A"
    if score >= Decimal("60"):
        return "B"
    if score >= Decimal("40"):
        return "C"
    return "D"


def score_to_band(score: Decimal) -> str:
    if score >= Decimal("75"):
        return "High"
    if score >= Decimal("45"):
        return "Medium"
    return "Low"


def _evaluate_factor(name: str, context: dict[str, Any]) -> tuple[float | None, str]:
    if name == "industry_fit":
        conf = context.get("industry_confidence")
        if conf is None:
            return None, "industry classification not yet available"
        val = max(0.0, min(1.0, float(conf)))
        return val, f"industry fit confidence {val:.2f}"

    if name == "profile_completeness":
        checks = (
            "canonical_name",
            "primary_category",
            "city",
            "phone_normalized",
            "website_normalized",
        )
        present = sum(1 for k in checks if context.get(k))
        return present / len(checks), f"{present}/{len(checks)} core profile fields present"

    if name == "phone_availability":
        phone = context.get("phone_normalized")
        if not phone:
            return None, "no normalized public phone available"
        return 1.0, "normalized public phone available"

    if name == "email_availability":
        email = context.get("email")
        if not email:
            return None, "no public email discovered"
        ver = str(context.get("email_verification_status") or "discovered")
        if ver in {"domain_verified", "mailbox_verified"}:
            return 1.0, f"public email available ({ver})"
        if ver == "format_valid":
            return 0.75, "public email available (syntax valid, deliverability unverified)"
        return 0.5, f"public email discovered ({ver})"

    if name == "website_quality":
        website = context.get("website_normalized")
        if not website:
            return None, "no website URL available"
        is_https = context.get("website_is_https")
        if is_https is True:
            return 1.0, "HTTPS website available"
        return 0.7, "website URL available (HTTPS status unknown or HTTP)"

    if name == "social_presence":
        socials = context.get("social_profiles")
        if socials is None:
            return None, "social profiles not checked"
        count = len(socials) if isinstance(socials, (list, tuple, set)) else 0
        if count == 0:
            return 0.0, "no public social profiles found"
        return min(1.0, count / 2.0), f"{count} public social profile(s) found"

    if name == "location_fit":
        target_cities = context.get("target_cities")
        city = str(context.get("city") or "").strip().lower()
        if not target_cities or not city:
            return None, "target area or business city unavailable"
        targets = {str(c).strip().lower() for c in target_cities if c}
        if city in targets:
            return 1.0, f"city '{city}' matches target area"
        return 0.2, f"city '{city}' outside configured target area"

    return None, f"factor '{name}' has no evaluator"


def compute_lead_score(
    context: dict[str, Any],
    *,
    weights: dict[str, float] | None = None,
    profile_id: str | None = None,
    rule_version: int = 1,
) -> LeadScoreResult:
    """Compute a deterministic 0–100 lead-priority score.

    Missing/unknown factors are excluded from the denominator so unknown data
    is never treated as a negative signal.
    """
    active_weights = weights if weights is not None else DEFAULT_WEIGHTS
    factor_results: list[FactorResult] = []
    positive: list[str] = []
    missing: list[str] = []

    weighted_sum = 0.0
    available_weight = 0.0

    for name in sorted(active_weights.keys()):
        weight = max(0.0, float(active_weights[name]))
        if weight == 0.0:
            continue
        raw_val, reason = _evaluate_factor(name, context)
        if raw_val is None:
            factor_results.append(
                FactorResult(
                    name=name,
                    weight=weight,
                    raw_value=None,
                    status="unknown",
                    reason=reason,
                )
            )
            missing.append(reason)
        else:
            factor_results.append(
                FactorResult(
                    name=name,
                    weight=weight,
                    raw_value=raw_val,
                    status="scored",
                    reason=reason,
                )
            )
            weighted_sum += raw_val * weight
            available_weight += weight
            if raw_val >= 0.7:
                positive.append(reason)

    if available_weight > 0.0:
        numeric = (weighted_sum / available_weight) * 100.0
    else:
        numeric = 0.0

    score = Decimal(str(max(0.0, min(100.0, numeric)))).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    return LeadScoreResult(
        score=score,
        grade=score_to_grade(score),
        band=score_to_band(score),
        profile_id=profile_id,
        rule_version=rule_version,
        factors=factor_results,
        positive_signals=positive,
        missing_information=missing,
        computed_at=datetime.now(UTC),
    )
