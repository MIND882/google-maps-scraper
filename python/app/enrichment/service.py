"""Transactional, workspace-scoped persistence for enrichment and verification."""

import uuid
from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.enrichment.base import EnrichedField, to_db_verification_status
from app.models.business import BusinessFieldValue
from app.models.enrichment import EnrichmentRecord, EnrichmentRun, VerificationEvent


class EnrichmentService:
    """Persists enrichment runs, records, verification events, and field provenance.

    Never modifies ``raw_observations``. Preserves conflicting values and history.
    """

    def __init__(self, session: Session) -> None:
        self.session = session

    def start_run(
        self,
        *,
        workspace_id: uuid.UUID,
        business_id: uuid.UUID,
        provider: str,
    ) -> EnrichmentRun:
        run = EnrichmentRun(
            workspace_id=workspace_id,
            business_id=business_id,
            provider=provider,
            status="running",
            started_at=datetime.now(UTC),
        )
        self.session.add(run)
        self.session.flush()
        return run

    def save_fields(
        self,
        *,
        run: EnrichmentRun,
        fields: list[EnrichedField],
    ) -> list[EnrichmentRecord]:
        """Persist discovered fields with idempotency and provenance tracking."""
        now = datetime.now(UTC)
        saved: list[EnrichmentRecord] = []

        for item in fields:
            # Idempotency: skip exact duplicate (business, field_name, normalized/raw value).
            existing = self.session.execute(
                select(EnrichmentRecord.id).where(
                    EnrichmentRecord.workspace_id == run.workspace_id,
                    EnrichmentRecord.business_id == run.business_id,
                    EnrichmentRecord.field_name == item.field_name,
                    EnrichmentRecord.field_value == item.field_value,
                )
            ).scalar_one_or_none()
            if existing is not None:
                continue

            record = EnrichmentRecord(
                workspace_id=run.workspace_id,
                business_id=run.business_id,
                run_id=run.id,
                field_name=item.field_name,
                field_value=item.field_value,
                normalized_value=item.normalized_value,
                source_url=item.source_url,
                source_type=item.source_type,
                verification_status=to_db_verification_status(item.verification_status),
                confidence=item.confidence,
                observed_at=now,
            )
            self.session.add(record)
            self.session.flush()
            saved.append(record)

            # Append-only verification event for email/phone/website.
            if item.field_name in {"email", "phone", "website"}:
                ver_result = (
                    "valid"
                    if item.verification_status.value in {"domain_verified", "mailbox_verified"}
                    else "unknown"
                )
                self.session.add(
                    VerificationEvent(
                        workspace_id=run.workspace_id,
                        business_id=run.business_id,
                        field_name=item.field_name,
                        field_value=item.field_value,
                        method="pattern",
                        result=ver_result,
                        detail={
                            "granular_status": item.verification_status.value,
                            "source_url": item.source_url,
                            **item.detail,
                        },
                        verified_at=now,
                    )
                )

            # Record field provenance without overwriting history.
            self._append_field_value(
                workspace_id=run.workspace_id,
                business_id=run.business_id,
                source_id=record.id,
                item=item,
            )

        run.status = "completed"
        run.finished_at = now
        self.session.flush()
        return saved

    def fail_run(self, *, run: EnrichmentRun, error_message: str) -> None:
        run.status = "failed"
        run.error_message = error_message
        run.finished_at = datetime.now(UTC)
        self.session.flush()

    def _append_field_value(
        self,
        *,
        workspace_id: uuid.UUID,
        business_id: uuid.UUID,
        source_id: uuid.UUID,
        item: EnrichedField,
    ) -> None:
        current = self.session.execute(
            select(BusinessFieldValue).where(
                BusinessFieldValue.business_id == business_id,
                BusinessFieldValue.field_name == item.field_name,
                BusinessFieldValue.is_current.is_(True),
            )
        ).scalar_one_or_none()

        if current is not None and current.field_value == item.field_value:
            return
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
                field_name=item.field_name,
                field_value=item.field_value,
                normalized_value=item.normalized_value,
                source_type="enrichment",
                source_id=source_id,
                confidence=item.confidence,
                is_current=True,
            )
        )
