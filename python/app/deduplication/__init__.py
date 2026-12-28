"""Persistent identity resolution, matching, merging, and observation processing."""

from app.deduplication.identity import IdentityCandidate, extract_identity_candidates
from app.deduplication.matcher import (
    GEO_MATCH_RADIUS_METERS,
    MatchResult,
    evaluate_fallback_match,
)
from app.deduplication.merge import merge_businesses
from app.deduplication.resolver import ObservationResolver, ResolutionResult

__all__ = [
    "GEO_MATCH_RADIUS_METERS",
    "IdentityCandidate",
    "MatchResult",
    "ObservationResolver",
    "ResolutionResult",
    "evaluate_fallback_match",
    "extract_identity_candidates",
    "merge_businesses",
]
