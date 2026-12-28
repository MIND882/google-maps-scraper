"""End-to-end post-ingestion orchestration: P4 -> P6 -> P7 (workspace-scoped).

Reuses existing P4 (ObservationResolver), P6 (IndustryClassificationService), and
P7 (LeadScoringService) without modifying immutable raw observations.
"""

import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.classification.service import IndustryClassificationService
from app.core.logging import get_logger
from app.deduplication.resolver import ObservationResolver
from app.models.business import Business
from app.models.classification import IndustryProfile
from app.scoring.service import LeadScoringService

logger = get_logger("app.workers.pipeline")


@dataclass(slots=True)
class PipelineCounters:
    normalized: int = 0
    linked_existing: int = 0
    classified: int = 0
    scored: int = 0
    failed: int = 0

    def to_dict(self) -> dict[str, int]:
        return {
            "normalized": self.normalized,
            "linked_existing": self.linked_existing,
            "classified": self.classified,
            "scored": self.scored,
            "processing_failed": self.failed,
        }


def process_workspace_observations(
    session: Session,
    *,
    workspace_id: uuid.UUID,
    limit: int = 200,
) -> PipelineCounters:
    """Process unlinked raw observations into normalized, classified, scored leads."""
    counters = PipelineCounters()
    resolver = ObservationResolver(session)
    classifier = IndustryClassificationService(session)
    scorer = LeadScoringService(session)

    resolutions = resolver.process_unlinked(workspace_id=workspace_id, limit=limit)
    seen_business_ids: list[uuid.UUID] = []
    for res in resolutions:
        if res.created:
            counters.normalized += 1
        elif not res.already_linked:
            counters.linked_existing += 1
        if res.business_id not in seen_business_ids:
            seen_business_ids.append(res.business_id)

    for biz_id in seen_business_ids:
        try:
            biz = session.execute(
                select(Business).where(
                    Business.id == biz_id,
                    Business.workspace_id == workspace_id,
                    Business.deleted_at.is_(None),
                )
            ).scalar_one_or_none()
            if biz is None:
                continue

            classifications = classifier.classify_business(business=biz, persist=True)
            if classifications:
                counters.classified += 1
                for outcome in classifications:
                    profile = session.get(IndustryProfile, uuid.UUID(outcome.profile_id))
                    if profile is not None:
                        scorer.score_business(
                            business=biz,
                            profile=profile,
                            industry_confidence=outcome.confidence,
                        )
                        counters.scored += 1
            session.commit()
        except Exception as exc:
            session.rollback()
            counters.failed += 1
            logger.warning(
                "pipeline_business_processing_failed",
                workspace_id=str(workspace_id),
                business_id=str(biz_id),
                error=str(exc),
            )

    logger.info(
        "pipeline_processing_completed",
        workspace_id=str(workspace_id),
        **counters.to_dict(),
    )
    return counters
