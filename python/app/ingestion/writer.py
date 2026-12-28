"""Transactional, workspace-scoped writer for immutable raw observations."""

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.models.business import Business
from app.models.job import ScrapeJobMetadata
from app.models.raw import IngestionError, RawObservation

logger = get_logger("app.ingestion.writer")


class IngestionStatus(StrEnum):
    INSERTED = "inserted"
    DUPLICATE = "duplicate"
    FAILED = "failed"


@dataclass(slots=True)
class IngestionResult:
    status: IngestionStatus
    workspace_id: uuid.UUID
    payload_hash: str | None = None
    observation_id: uuid.UUID | None = None
    error_id: uuid.UUID | None = None
    sanitized: bool = False
    error_message: str | None = None


@dataclass(slots=True)
class BatchIngestionResult:
    inserted: int = 0
    duplicate: int = 0
    failed: int = 0
    results: list[IngestionResult] = field(default_factory=list)


class RawObservationWriter:
    """Append-only writer for ``raw_observations`` and ``ingestion_errors``.

    Never updates ``raw_payload``. On ``(workspace_id, payload_hash)`` conflict,
    no second row is inserted; instead approved sighting counters/timestamps are
    updated and a structured log event is emitted.
    """

    def __init__(self, session: Session) -> None:
        self.session = session

    def write_observation(
        self,
        *,
        workspace_id: uuid.UUID,
        raw_payload: dict[str, Any],
        payload_hash: str,
        sanitized: bool = False,
        source: str = "google_maps",
        source_job_id: str = "",
        search_query: str = "",
        scrape_job_id: int | None = None,
        scrape_job_metadata_id: uuid.UUID | None = None,
        observed_at: datetime | None = None,
    ) -> IngestionResult:
        now = datetime.now(UTC)
        obs_time = observed_at or now
        place_id = _opt_str(raw_payload.get("place_id"))
        data_id = _opt_str(raw_payload.get("data_id"))
        cid = _opt_str(raw_payload.get("cid"))
        link = _opt_str(raw_payload.get("link"))

        stmt = (
            pg_insert(RawObservation)
            .values(
                workspace_id=workspace_id,
                scrape_job_id=scrape_job_id,
                source=source,
                source_job_id=source_job_id,
                search_query=search_query,
                place_id=place_id,
                data_id=data_id,
                cid=cid,
                link=link,
                raw_payload=raw_payload,
                payload_hash=payload_hash,
                observed_at=obs_time,
                ingested_at=now,
                ingestion_status="ingested",
            )
            .on_conflict_do_nothing(
                index_elements=["workspace_id", "payload_hash"],
            )
            .returning(RawObservation.id)
        )

        inserted_id = self.session.execute(stmt).scalar_one_or_none()
        if inserted_id is not None:
            if scrape_job_metadata_id is not None:
                self._increment_job_result_count(
                    workspace_id=workspace_id,
                    scrape_job_metadata_id=scrape_job_metadata_id,
                )
            logger.info(
                "raw_observation_inserted",
                workspace_id=str(workspace_id),
                observation_id=str(inserted_id),
                payload_hash=payload_hash,
                sanitized=sanitized,
            )
            return IngestionResult(
                status=IngestionStatus.INSERTED,
                workspace_id=workspace_id,
                payload_hash=payload_hash,
                observation_id=inserted_id,
                sanitized=sanitized,
            )

        existing = self.session.execute(
            select(RawObservation.id, RawObservation.business_id).where(
                RawObservation.workspace_id == workspace_id,
                RawObservation.payload_hash == payload_hash,
            )
        ).one_or_none()

        existing_id = existing.id if existing is not None else None
        business_id = existing.business_id if existing is not None else None

        if business_id is not None:
            self.session.execute(
                update(Business)
                .where(
                    Business.id == business_id,
                    Business.workspace_id == workspace_id,
                )
                .values(
                    observation_count=Business.observation_count + 1,
                    last_seen_at=now,
                    updated_at=now,
                )
            )

        if scrape_job_metadata_id is not None:
            self._increment_job_result_count(
                workspace_id=workspace_id,
                scrape_job_metadata_id=scrape_job_metadata_id,
            )

        logger.info(
            "raw_observation_duplicate_sighting",
            workspace_id=str(workspace_id),
            existing_observation_id=str(existing_id) if existing_id else None,
            business_id=str(business_id) if business_id else None,
            payload_hash=payload_hash,
        )
        return IngestionResult(
            status=IngestionStatus.DUPLICATE,
            workspace_id=workspace_id,
            payload_hash=payload_hash,
            observation_id=existing_id,
            sanitized=sanitized,
        )

    def write_error(
        self,
        *,
        workspace_id: uuid.UUID,
        error_type: str,
        error_message: str,
        raw_payload: dict[str, Any] | None = None,
        scrape_job_id: int | None = None,
    ) -> IngestionError:
        err = IngestionError(
            workspace_id=workspace_id,
            scrape_job_id=scrape_job_id,
            raw_payload=raw_payload,
            error_type=error_type,
            error_message=error_message,
        )
        self.session.add(err)
        self.session.flush()
        logger.warning(
            "raw_observation_ingestion_error",
            workspace_id=str(workspace_id),
            error_id=str(err.id),
            error_type=error_type,
            error_message=error_message,
        )
        return err

    def _increment_job_result_count(
        self,
        *,
        workspace_id: uuid.UUID,
        scrape_job_metadata_id: uuid.UUID,
    ) -> None:
        self.session.execute(
            update(ScrapeJobMetadata)
            .where(
                ScrapeJobMetadata.id == scrape_job_metadata_id,
                ScrapeJobMetadata.workspace_id == workspace_id,
            )
            .values(result_count=ScrapeJobMetadata.result_count + 1)
        )


def _opt_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None
