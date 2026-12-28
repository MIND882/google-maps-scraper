"""Unit and service tests for P2 raw data ingestion."""

import uuid
from unittest.mock import MagicMock

from app.ingestion.hashing import compute_payload_hash
from app.ingestion.sanitize import sanitize_json
from app.ingestion.service import IngestionService, PayloadValidationError, validate_payload
from app.ingestion.writer import IngestionStatus, RawObservationWriter


def test_nested_nul_sanitization_keys_and_values() -> None:
    payload = {
        "ti\x00tle": "Acme\x00 Corp",
        "nested": {
            "items": ["a\x00b", {"k\x00ey": "val\x00ue"}, 42, None],
            "ok": True,
        },
        "tuple_val": ("x\x00y", "z"),
    }
    cleaned, changed = sanitize_json(payload)
    assert changed is True
    assert cleaned == {
        "title": "Acme Corp",
        "nested": {
            "items": ["ab", {"key": "value"}, 42, None],
            "ok": True,
        },
        "tuple_val": ["xy", "z"],
    }


def test_sanitization_reports_false_when_clean() -> None:
    payload = {"title": "Clean Cafe", "rating": 4.5}
    cleaned, changed = sanitize_json(payload)
    assert changed is False
    assert cleaned == payload


def test_deterministic_hashing_ignores_key_order() -> None:
    a = {"b": 2, "a": {"y": 1, "x": 0}}
    b = {"a": {"x": 0, "y": 1}, "b": 2}
    assert compute_payload_hash(a) == compute_payload_hash(b)


def test_different_payloads_produce_different_hashes() -> None:
    h1 = compute_payload_hash({"title": "Cafe A", "place_id": "p1"})
    h2 = compute_payload_hash({"title": "Cafe B", "place_id": "p1"})
    assert h1 != h2


def test_validate_payload_rejects_invalid_inputs() -> None:
    for bad in (None, "text", ["list"], {}, 123):
        try:
            validate_payload(bad)
            raise AssertionError(f"Expected PayloadValidationError for {bad!r}")
        except PayloadValidationError:
            pass


def test_ingest_invalid_payload_records_ingestion_error() -> None:
    session = MagicMock()
    service = IngestionService(session)
    ws_id = uuid.uuid4()

    result = service.ingest_one(workspace_id=ws_id, payload="not-a-dict")

    assert result.status is IngestionStatus.FAILED
    assert result.workspace_id == ws_id
    assert result.error_message is not None
    assert session.add.called
    assert session.flush.called
    assert session.commit.called


def test_ingest_inserts_new_observation_and_commits() -> None:
    session = MagicMock()
    inserted_id = uuid.uuid4()
    session.execute.return_value.scalar_one_or_none.return_value = inserted_id

    service = IngestionService(session)
    ws_id = uuid.uuid4()
    result = service.ingest_one(
        workspace_id=ws_id,
        payload={"title": "Cafe\x00 One", "place_id": "ChIJ123"},
    )

    assert result.status is IngestionStatus.INSERTED
    assert result.observation_id == inserted_id
    assert result.workspace_id == ws_id
    assert result.sanitized is True
    assert result.payload_hash == compute_payload_hash(
        {"title": "Cafe One", "place_id": "ChIJ123"}
    )
    assert session.commit.called


def test_ingest_duplicate_does_not_overwrite_raw_payload_and_updates_sightings() -> None:
    session = MagicMock()
    existing_obs_id = uuid.uuid4()
    business_id = uuid.uuid4()

    insert_exec = MagicMock()
    insert_exec.scalar_one_or_none.return_value = None
    select_exec = MagicMock()
    existing_row = MagicMock()
    existing_row.id = existing_obs_id
    existing_row.business_id = business_id
    select_exec.one_or_none.return_value = existing_row
    update_biz_exec = MagicMock()
    update_job_exec = MagicMock()

    session.execute.side_effect = [insert_exec, select_exec, update_biz_exec, update_job_exec]

    writer = RawObservationWriter(session)
    ws_id = uuid.uuid4()
    job_meta_id = uuid.uuid4()
    payload = {"title": "Cafe One", "place_id": "ChIJ123"}
    payload_hash = compute_payload_hash(payload)

    result = writer.write_observation(
        workspace_id=ws_id,
        raw_payload=payload,
        payload_hash=payload_hash,
        scrape_job_metadata_id=job_meta_id,
    )

    assert result.status is IngestionStatus.DUPLICATE
    assert result.observation_id == existing_obs_id
    assert result.workspace_id == ws_id
    # INSERT (ON CONFLICT DO NOTHING) + SELECT existing + UPDATE businesses + UPDATE job_metadata
    assert session.execute.call_count == 4
    # Confirm no UPDATE statement ever targets raw_observations.
    for call in session.execute.call_args_list[2:]:
        stmt = call.args[0]
        assert stmt.table.name in {"businesses", "scrape_job_metadata"}


def test_ingest_rolls_back_and_records_error_on_db_failure() -> None:
    session = MagicMock()
    session.execute.side_effect = RuntimeError("db write failed")

    service = IngestionService(session)
    ws_id = uuid.uuid4()
    result = service.ingest_one(
        workspace_id=ws_id,
        payload={"title": "Cafe Fail", "place_id": "ChIJ999"},
    )

    assert result.status is IngestionStatus.FAILED
    assert result.error_message == "db write failed"
    assert session.rollback.called
    assert session.add.called
    assert session.commit.called


def test_workspace_isolation_in_insert_statement() -> None:
    session = MagicMock()
    session.execute.return_value.scalar_one_or_none.return_value = uuid.uuid4()

    writer = RawObservationWriter(session)
    ws_a = uuid.uuid4()
    ws_b = uuid.uuid4()
    payload = {"title": "Same Place", "place_id": "ChIJSAME"}
    payload_hash = compute_payload_hash(payload)

    res_a = writer.write_observation(
        workspace_id=ws_a, raw_payload=payload, payload_hash=payload_hash
    )
    res_b = writer.write_observation(
        workspace_id=ws_b, raw_payload=payload, payload_hash=payload_hash
    )

    assert res_a.workspace_id == ws_a
    assert res_b.workspace_id == ws_b
    assert res_a.workspace_id != res_b.workspace_id
