"""Unit tests for P4 identity extraction, fallback matching, merge, and resolution."""

import uuid
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest

from app.deduplication.identity import extract_identity_candidates
from app.deduplication.matcher import evaluate_fallback_match
from app.deduplication.merge import merge_businesses
from app.deduplication.resolver import ObservationResolver
from app.models.business import Business
from app.models.raw import RawObservation
from app.normalization.business import normalize_entry
from app.scraping.schemas import PlaceEntry


def test_identity_priority_order() -> None:
    entry = PlaceEntry(
        title="Acme",
        place_id="ChIJ1",
        data_id="0x1:0x2",
        cid="999",
        link="https://maps.google.com/?cid=999",
        plus_code="7JFJ3VQP+2X",
    )
    idents = extract_identity_candidates(normalize_entry(entry))
    assert [i.identity_type for i in idents] == [
        "place_id",
        "data_id",
        "cid",
        "link",
        "plus_code",
    ]
    assert idents[0].is_primary is True


def test_fallback_never_merges_on_name_alone() -> None:
    candidate = normalize_entry(PlaceEntry(title="Star Cafe"))
    res = evaluate_fallback_match(
        candidate,
        existing_normalized_name="star cafe",
        existing_phone_normalized="+919820011111",
        existing_lat=19.076,
        existing_lon=72.877,
    )
    assert res.matched is False
    assert res.reason == "name_only_insufficient"


def test_fallback_matches_name_plus_phone() -> None:
    candidate = normalize_entry(PlaceEntry(title="Star Cafe", phone="+91 98200 11111"))
    res = evaluate_fallback_match(
        candidate,
        existing_normalized_name="star cafe",
        existing_phone_normalized="+919820011111",
        existing_lat=None,
        existing_lon=None,
    )
    assert res.matched is True
    assert res.reason == "normalized_name_and_phone"
    assert res.identity_type == "phone_name"


def test_fallback_matches_name_plus_geo_within_100m() -> None:
    candidate = normalize_entry(
        PlaceEntry(title="Star Cafe", latitude=19.0760, longitude=72.8777)
    )
    res = evaluate_fallback_match(
        candidate,
        existing_normalized_name="star cafe",
        existing_phone_normalized=None,
        existing_lat=19.0763,
        existing_lon=72.8778,
    )
    assert res.matched is True
    assert res.reason == "normalized_name_and_geo"
    assert res.identity_type == "geo_name"


def test_resolve_observation_is_idempotent_when_already_linked() -> None:
    session = MagicMock()
    ws_id = uuid.uuid4()
    biz_id = uuid.uuid4()
    obs = RawObservation(
        id=uuid.uuid4(),
        workspace_id=ws_id,
        business_id=biz_id,
        raw_payload={"title": "Already Linked"},
        payload_hash="abc",
        observed_at=datetime.now(UTC),
    )

    result = ObservationResolver(session).resolve_observation(obs)
    assert result.already_linked is True
    assert result.created is False
    assert result.business_id == biz_id
    assert not session.execute.called


def test_merge_businesses_rejects_cross_workspace() -> None:
    session = MagicMock()
    ws_a = uuid.uuid4()
    ws_b = uuid.uuid4()
    s_id = uuid.uuid4()
    m_id = uuid.uuid4()

    survivor = Business(id=s_id, workspace_id=ws_a, canonical_name="A")
    merged = Business(id=m_id, workspace_id=ws_b, canonical_name="B")
    session.get.side_effect = [survivor, merged]

    with pytest.raises(ValueError, match="across workspaces"):
        merge_businesses(
            session,
            workspace_id=ws_a,
            survivor_id=s_id,
            merged_id=m_id,
            reason="test",
        )


def test_merge_businesses_records_audit_and_repoints() -> None:
    session = MagicMock()
    ws_id = uuid.uuid4()
    s_id = uuid.uuid4()
    m_id = uuid.uuid4()
    now = datetime.now(UTC)

    survivor = Business(
        id=s_id,
        workspace_id=ws_id,
        canonical_name="Acme",
        observation_count=2,
        last_seen_at=now,
    )
    merged = Business(
        id=m_id,
        workspace_id=ws_id,
        canonical_name="Acme Corp",
        observation_count=3,
        last_seen_at=now,
    )
    session.get.side_effect = [survivor, merged]

    audit = merge_businesses(
        session,
        workspace_id=ws_id,
        survivor_id=s_id,
        merged_id=m_id,
        reason="duplicate place_id",
        merged_by="system",
    )

    assert audit.survivor_business_id == s_id
    assert audit.merged_business_id == m_id
    assert survivor.observation_count == 5
    assert merged.status == "merged"
    assert session.add.called
    assert session.flush.called
