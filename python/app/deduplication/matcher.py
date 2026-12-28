"""Confidence-gated fallback matching (never merges on business name alone)."""

from dataclasses import dataclass

from app.normalization.business import NormalizedBusiness
from app.scraping.grid import haversine_meters

GEO_MATCH_RADIUS_METERS = 100.0
MIN_AUTO_MERGE_CONFIDENCE = 0.85


@dataclass(frozen=True, slots=True)
class MatchResult:
    matched: bool
    reason: str
    confidence: float
    identity_type: str | None = None


def evaluate_fallback_match(
    candidate: NormalizedBusiness,
    *,
    existing_normalized_name: str,
    existing_phone_normalized: str | None,
    existing_lat: float | None,
    existing_lon: float | None,
) -> MatchResult:
    """Evaluate non-ID fallback match between two businesses in the same workspace.

    Strict rule: **never merge on business name alone**.
    """
    if not candidate.normalized_name or not existing_normalized_name:
        return MatchResult(False, "missing_normalized_name", 0.0)

    if candidate.normalized_name != existing_normalized_name:
        return MatchResult(False, "name_mismatch", 0.0)

    # Strong fallback: normalized name + matching E.164 phone.
    if (
        candidate.phone_normalized
        and existing_phone_normalized
        and candidate.phone_normalized == existing_phone_normalized
    ):
        return MatchResult(True, "normalized_name_and_phone", 0.92, identity_type="phone_name")

    # Geo fallback: normalized name + distance < 100 m.
    if (
        candidate.latitude is not None
        and candidate.longitude is not None
        and existing_lat is not None
        and existing_lon is not None
    ):
        distance = haversine_meters(
            candidate.latitude, candidate.longitude, existing_lat, existing_lon
        )
        if distance <= GEO_MATCH_RADIUS_METERS:
            return MatchResult(True, "normalized_name_and_geo", 0.88, identity_type="geo_name")

    return MatchResult(False, "name_only_insufficient", 0.30)
