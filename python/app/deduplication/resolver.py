"""Transactional, idempotent observation resolver creating business master records."""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.deduplication.identity import IdentityCandidate, extract_identity_candidates
from app.deduplication.matcher import evaluate_fallback_match
from app.models.business import Business, BusinessFieldValue, BusinessIdentity
from app.models.raw import RawObservation
from app.normalization.business import NormalizedBusiness, normalize_entry
from app.scraping.schemas import PlaceEntry


@dataclass(slots=True)
class ResolutionResult:
    observation_id: uuid.UUID
    business_id: uuid.UUID
    created: bool
    matched_by: str
    already_linked: bool = False


class ObservationResolver:
    """Resolves raw observations into canonical ``businesses`` records.

    Idempotent: if ``raw_observations.business_id`` is already populated, it
    returns immediately without creating duplicate records.
    Never modifies ``raw_observations.raw_payload``.
    """

    def __init__(self, session: Session, *, default_region: str = "IN") -> None:
        self.session = session
        self.default_region = default_region

    def resolve_observation(self, observation: RawObservation) -> ResolutionResult:
        """Resolve a single ``RawObservation`` within its own workspace."""
        if observation.business_id is not None:
            return ResolutionResult(
                observation_id=observation.id,
                business_id=observation.business_id,
                created=False,
                matched_by="already_linked",
                already_linked=True,
            )

        entry = PlaceEntry.model_validate(observation.raw_payload)
        candidate = normalize_entry(entry, default_region=self.default_region)
        identities = extract_identity_candidates(candidate)
        now = datetime.now(UTC)

        business, matched_by = self._find_existing_business(
            workspace_id=observation.workspace_id,
            candidate=candidate,
            identities=identities,
        )

        created = False
        if business is None:
            business = Business(
                workspace_id=observation.workspace_id,
                canonical_name=candidate.canonical_name,
                normalized_name=candidate.normalized_name,
                primary_category=candidate.primary_category,
                categories=candidate.categories,
                status="active",
                street=candidate.street,
                city=candidate.city,
                state=candidate.state,
                postal_code=candidate.postal_code,
                country=candidate.country,
                latitude=candidate.latitude,
                longitude=candidate.longitude,
                phone_normalized=candidate.phone_normalized,
                website_normalized=candidate.website_normalized,
                place_id=candidate.place_id,
                data_id=candidate.data_id,
                cid=candidate.cid,
                plus_code=candidate.plus_code,
                review_count=candidate.review_count,
                review_rating=candidate.review_rating,
                first_seen_at=observation.observed_at,
                last_seen_at=observation.observed_at,
                observation_count=1,
            )
            self.session.add(business)
            self.session.flush()
            created = True
            matched_by = "new_business"
        else:
            business.observation_count += 1
            business.last_seen_at = max(business.last_seen_at, observation.observed_at)
            business.updated_at = now
            self._fill_missing_fields(business, candidate)

        self._upsert_identities(
            workspace_id=observation.workspace_id,
            business_id=business.id,
            identities=identities,
            observed_at=observation.observed_at,
        )
        self._record_field_values(
            workspace_id=observation.workspace_id,
            business_id=business.id,
            observation_id=observation.id,
            candidate=candidate,
        )

        # Link observation to resolved business; raw_payload is NEVER modified.
        observation.business_id = business.id
        self.session.flush()

        return ResolutionResult(
            observation_id=observation.id,
            business_id=business.id,
            created=created,
            matched_by=matched_by,
        )

    def process_unlinked(
        self, *, workspace_id: uuid.UUID, limit: int = 100
    ) -> list[ResolutionResult]:
        """Process up to ``limit`` unlinked observations in ``workspace_id``."""
        rows = self.session.execute(
            select(RawObservation)
            .where(
                RawObservation.workspace_id == workspace_id,
                RawObservation.business_id.is_(None),
            )
            .order_by(RawObservation.ingested_at.asc())
            .limit(limit)
        ).scalars()

        results: list[ResolutionResult] = []
        for obs in rows:
            results.append(self.resolve_observation(obs))
        self.session.commit()
        return results

    def _find_existing_business(
        self,
        *,
        workspace_id: uuid.UUID,
        candidate: NormalizedBusiness,
        identities: list[IdentityCandidate],
    ) -> tuple[Business | None, str]:
        # 1–5: deterministic identity priority lookup in business_identities.
        for ident in identities:
            biz_id = self.session.execute(
                select(BusinessIdentity.business_id).where(
                    BusinessIdentity.workspace_id == workspace_id,
                    BusinessIdentity.identity_type == ident.identity_type,
                    BusinessIdentity.identity_value == ident.identity_value,
                )
            ).scalar_one_or_none()
            if biz_id is not None:
                biz = self.session.get(Business, biz_id)
                if biz is not None and biz.status == "active" and biz.deleted_at is None:
                    return biz, ident.identity_type

        # 6: confidence-gated fallback (normalized name + phone or <100m geo).
        if not candidate.normalized_name:
            return None, ""

        potential = self.session.execute(
            select(Business).where(
                Business.workspace_id == workspace_id,
                Business.normalized_name == candidate.normalized_name,
                Business.status == "active",
                Business.deleted_at.is_(None),
            )
        ).scalars()

        for existing in potential:
            match = evaluate_fallback_match(
                candidate,
                existing_normalized_name=existing.normalized_name,
                existing_phone_normalized=existing.phone_normalized,
                existing_lat=existing.latitude,
                existing_lon=existing.longitude,
            )
            if match.matched:
                return existing, match.reason

        return None, ""

    def _fill_missing_fields(self, business: Business, candidate: NormalizedBusiness) -> None:
        if not business.phone_normalized and candidate.phone_normalized:
            business.phone_normalized = candidate.phone_normalized
        if not business.website_normalized and candidate.website_normalized:
            business.website_normalized = candidate.website_normalized
        if not business.place_id and candidate.place_id:
            business.place_id = candidate.place_id
        if not business.data_id and candidate.data_id:
            business.data_id = candidate.data_id
        if not business.cid and candidate.cid:
            business.cid = candidate.cid
        if not business.plus_code and candidate.plus_code:
            business.plus_code = candidate.plus_code

    def _upsert_identities(
        self,
        *,
        workspace_id: uuid.UUID,
        business_id: uuid.UUID,
        identities: list[IdentityCandidate],
        observed_at: datetime,
    ) -> None:
        for ident in identities:
            existing = self.session.execute(
                select(BusinessIdentity).where(
                    BusinessIdentity.workspace_id == workspace_id,
                    BusinessIdentity.identity_type == ident.identity_type,
                    BusinessIdentity.identity_value == ident.identity_value,
                )
            ).scalar_one_or_none()
            if existing is not None:
                existing.observation_count += 1
                existing.last_seen_at = max(existing.last_seen_at, observed_at)
            else:
                self.session.add(
                    BusinessIdentity(
                        workspace_id=workspace_id,
                        business_id=business_id,
                        identity_type=ident.identity_type,
                        identity_value=ident.identity_value,
                        source="google_maps",
                        is_primary=ident.is_primary,
                        confidence=ident.confidence,
                        first_seen_at=observed_at,
                        last_seen_at=observed_at,
                        observation_count=1,
                    )
                )

    def _record_field_values(
        self,
        *,
        workspace_id: uuid.UUID,
        business_id: uuid.UUID,
        observation_id: uuid.UUID,
        candidate: NormalizedBusiness,
    ) -> None:
        pairs: list[tuple[str, str | None, str | None]] = [
            ("title", candidate.canonical_name, candidate.normalized_name),
            ("phone", candidate.phone_raw, candidate.phone_normalized),
            ("website", candidate.website_raw, candidate.website_normalized),
            ("address", candidate.address_normalized or None, candidate.address_normalized or None),
            ("category", candidate.primary_category, candidate.primary_category),
        ]
        for field_name, raw_val, norm_val in pairs:
            if not raw_val:
                continue
            current = self.session.execute(
                select(BusinessFieldValue).where(
                    BusinessFieldValue.business_id == business_id,
                    BusinessFieldValue.field_name == field_name,
                    BusinessFieldValue.is_current.is_(True),
                )
            ).scalar_one_or_none()
            if current is not None and current.field_value == raw_val:
                continue
            if current is not None:
                self.session.execute(
                    update(BusinessFieldValue)
                    .where(BusinessFieldValue.id == current.id)
                    .values(is_current=False)
                )
            self.session.add(
                BusinessFieldValue(
                    workspace_id=workspace_id,
                    business_id=business_id,
                    field_name=field_name,
                    field_value=raw_val,
                    normalized_value=norm_val,
                    source_type="raw_observation",
                    source_id=observation_id,
                    confidence=1.0,
                    is_current=True,
                )
            )
