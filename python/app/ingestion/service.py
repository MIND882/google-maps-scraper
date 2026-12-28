"""Orchestration service for raw scraped business payload ingestion."""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from app.ingestion.hashing import compute_payload_hash
from app.ingestion.sanitize import sanitize_json
from app.ingestion.writer import (
    BatchIngestionResult,
    IngestionResult,
    IngestionStatus,
    RawObservationWriter,
)


class PayloadValidationError(ValueError):
    """Raised when an incoming raw scraped payload cannot be accepted."""


def validate_payload(payload: Any) -> dict[str, Any]:
    """Validate that a scraped business payload is a non-empty JSON object."""
    if not isinstance(payload, dict):
        raise PayloadValidationError(
            f"payload must be a JSON object (dict), got {type(payload).__name__}"
        )
    if not payload:
        raise PayloadValidationError("payload must not be empty")
    return payload


class IngestionService:
    """Validates, sanitizes, hashes, and persists raw observations transactionally."""

    def __init__(self, session: Session) -> None:
        self.session = session
        self.writer = RawObservationWriter(session)

    def ingest_one(
        self,
        *,
        workspace_id: uuid.UUID,
        payload: Any,
        source: str = "google_maps",
        source_job_id: str = "",
        search_query: str = "",
        scrape_job_id: int | None = None,
        scrape_job_metadata_id: uuid.UUID | None = None,
        observed_at: datetime | None = None,
    ) -> IngestionResult:
        """Ingest a single raw payload within its own transaction boundary."""
        try:
            validated = validate_payload(payload)
            sanitized_payload, was_sanitized = sanitize_json(validated)
            payload_hash = compute_payload_hash(sanitized_payload)
        except PayloadValidationError as exc:
            error_payload = payload if isinstance(payload, dict) else {"raw_value": str(payload)}
            sanitized_err, _ = sanitize_json(error_payload)
            err = self.writer.write_error(
                workspace_id=workspace_id,
                error_type="validation_error",
                error_message=str(exc),
                raw_payload=sanitized_err,
                scrape_job_id=scrape_job_id,
            )
            self.session.commit()
            return IngestionResult(
                status=IngestionStatus.FAILED,
                workspace_id=workspace_id,
                error_id=err.id,
                error_message=str(exc),
            )

        try:
            result = self.writer.write_observation(
                workspace_id=workspace_id,
                raw_payload=sanitized_payload,
                payload_hash=payload_hash,
                sanitized=was_sanitized,
                source=source,
                source_job_id=source_job_id,
                search_query=search_query,
                scrape_job_id=scrape_job_id,
                scrape_job_metadata_id=scrape_job_metadata_id,
                observed_at=observed_at,
            )
            self.session.commit()
            return result
        except Exception as exc:
            self.session.rollback()
            err = self.writer.write_error(
                workspace_id=workspace_id,
                error_type=type(exc).__name__,
                error_message=str(exc),
                raw_payload=sanitized_payload,
                scrape_job_id=scrape_job_id,
            )
            self.session.commit()
            return IngestionResult(
                status=IngestionStatus.FAILED,
                workspace_id=workspace_id,
                payload_hash=payload_hash,
                error_id=err.id,
                sanitized=was_sanitized,
                error_message=str(exc),
            )

    def ingest_batch(
        self,
        *,
        workspace_id: uuid.UUID,
        payloads: list[Any],
        source: str = "google_maps",
        source_job_id: str = "",
        search_query: str = "",
        scrape_job_id: int | None = None,
        scrape_job_metadata_id: uuid.UUID | None = None,
    ) -> BatchIngestionResult:
        """Ingest a batch of payloads, isolating per-record failures."""
        batch = BatchIngestionResult()
        for item in payloads:
            result = self.ingest_one(
                workspace_id=workspace_id,
                payload=item,
                source=source,
                source_job_id=source_job_id,
                search_query=search_query,
                scrape_job_id=scrape_job_id,
                scrape_job_metadata_id=scrape_job_metadata_id,
            )
            batch.results.append(result)
            if result.status is IngestionStatus.INSERTED:
                batch.inserted += 1
            elif result.status is IngestionStatus.DUPLICATE:
                batch.duplicate += 1
            else:
                batch.failed += 1
        return batch


def ingest_observation(
    session: Session,
    *,
    workspace_id: uuid.UUID,
    payload: Any,
    **kwargs: Any,
) -> IngestionResult:
    """Convenience function to ingest a single raw observation."""
    return IngestionService(session).ingest_one(
        workspace_id=workspace_id,
        payload=payload,
        **kwargs,
    )
