"""Tests for P10 end-to-end post-ingestion orchestration (P4 -> P6 -> P7)."""

import uuid
from unittest.mock import MagicMock, patch

from app.classification.rules import ClassificationResult
from app.deduplication.resolver import ResolutionResult
from app.models.business import Business
from app.models.classification import IndustryProfile
from app.workers.pipeline import process_workspace_observations


def test_pipeline_runs_resolve_classify_and_score() -> None:
    ws_id = uuid.uuid4()
    biz_id = uuid.uuid4()
    profile_id = uuid.uuid4()
    obs_id = uuid.uuid4()

    biz = Business(id=biz_id, workspace_id=ws_id, canonical_name="Acme Loans")
    profile = IndustryProfile(
        id=profile_id, workspace_id=ws_id, name="Loans", slug="loans", version=1
    )

    session = MagicMock()
    session.execute.return_value.scalar_one_or_none.return_value = biz
    session.get.return_value = profile

    with (
        patch("app.workers.pipeline.ObservationResolver") as mock_resolver,
        patch("app.workers.pipeline.IndustryClassificationService") as mock_classifier,
        patch("app.workers.pipeline.LeadScoringService") as mock_scorer,
    ):
        mock_resolver.return_value.process_unlinked.return_value = [
            ResolutionResult(
                observation_id=obs_id,
                business_id=biz_id,
                created=True,
                matched_by="new_business",
            )
        ]
        mock_classifier.return_value.classify_business.return_value = [
            ClassificationResult(
                profile_id=str(profile_id),
                slug="loans",
                industry="Loans",
                sub_industry="MSME",
                confidence=0.9,
            )
        ]
        counters = process_workspace_observations(session, workspace_id=ws_id)

    assert counters.normalized == 1
    assert counters.classified == 1
    assert counters.scored == 1
    assert counters.failed == 0
    assert mock_scorer.return_value.score_business.called


def test_pipeline_isolates_per_business_errors() -> None:
    ws_id = uuid.uuid4()
    biz_a = uuid.uuid4()
    biz_b = uuid.uuid4()

    session = MagicMock()
    session.execute.side_effect = [
        RuntimeError("transient error"),
        MagicMock(
            scalar_one_or_none=MagicMock(
                return_value=Business(id=biz_b, workspace_id=ws_id, canonical_name="Safe Biz")
            )
        ),
    ]

    with (
        patch("app.workers.pipeline.ObservationResolver") as mock_resolver,
        patch("app.workers.pipeline.IndustryClassificationService") as mock_classifier,
    ):
        mock_resolver.return_value.process_unlinked.return_value = [
            ResolutionResult(
                observation_id=uuid.uuid4(),
                business_id=biz_a,
                created=True,
                matched_by="new_business",
            ),
            ResolutionResult(
                observation_id=uuid.uuid4(),
                business_id=biz_b,
                created=True,
                matched_by="new_business",
            ),
        ]
        mock_classifier.return_value.classify_business.return_value = []
        counters = process_workspace_observations(session, workspace_id=ws_id)

    assert counters.normalized == 2
    assert counters.failed == 1
    assert session.rollback.called
