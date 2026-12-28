"""Ordered external identity key extraction (approved priority order)."""

from dataclasses import dataclass

from app.normalization.business import NormalizedBusiness


@dataclass(frozen=True, slots=True)
class IdentityCandidate:
    identity_type: str
    identity_value: str
    is_primary: bool
    confidence: float


def extract_identity_candidates(candidate: NormalizedBusiness) -> list[IdentityCandidate]:
    """Return ordered identity keys for lookup in ``business_identities``.

    Priority:
    1. place_id
    2. data_id
    3. cid
    4. canonical link / website
    5. plus_code
    """
    ordered: list[IdentityCandidate] = []
    if candidate.place_id:
        ordered.append(IdentityCandidate("place_id", candidate.place_id, True, 1.0))
    if candidate.data_id:
        ordered.append(IdentityCandidate("data_id", candidate.data_id, not ordered, 0.99))
    if candidate.cid:
        ordered.append(IdentityCandidate("cid", candidate.cid, not ordered, 0.98))
    if candidate.link:
        ordered.append(IdentityCandidate("link", candidate.link, False, 0.92))
    if candidate.plus_code:
        ordered.append(IdentityCandidate("plus_code", candidate.plus_code, False, 0.88))
    return ordered
