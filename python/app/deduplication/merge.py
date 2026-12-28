"""Auditable workspace-scoped business merge operation."""

import uuid
from datetime import UTC, datetime

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.models.business import Business, BusinessFieldValue, BusinessIdentity, BusinessMerge
from app.models.raw import RawObservation


def merge_businesses(
    session: Session,
    *,
    workspace_id: uuid.UUID,
    survivor_id: uuid.UUID,
    merged_id: uuid.UUID,
    reason: str,
    merged_by: str = "system",
) -> BusinessMerge:
    """Merge ``merged_id`` into ``survivor_id`` within the same workspace.

    Preserves audit trail in ``business_merges``, repoints observations and
    identities, and marks the merged business as ``status='merged'``.
    Never deletes ``raw_observations`` or modifies ``raw_payload``.
    """
    if survivor_id == merged_id:
        raise ValueError("cannot merge a business into itself")

    survivor = session.get(Business, survivor_id)
    merged = session.get(Business, merged_id)
    if survivor is None or merged is None:
        raise ValueError("survivor or merged business does not exist")
    if survivor.workspace_id != workspace_id or merged.workspace_id != workspace_id:
        raise ValueError("cannot merge businesses across workspaces")

    now = datetime.now(UTC)

    # Repoint raw observations (raw_payload untouched).
    session.execute(
        update(RawObservation)
        .where(
            RawObservation.workspace_id == workspace_id,
            RawObservation.business_id == merged_id,
        )
        .values(business_id=survivor_id)
    )

    # Repoint identities.
    session.execute(
        update(BusinessIdentity)
        .where(
            BusinessIdentity.workspace_id == workspace_id,
            BusinessIdentity.business_id == merged_id,
        )
        .values(business_id=survivor_id)
    )

    # Demote merged business field values from current pointer before repointing.
    session.execute(
        update(BusinessFieldValue)
        .where(
            BusinessFieldValue.workspace_id == workspace_id,
            BusinessFieldValue.business_id == merged_id,
            BusinessFieldValue.is_current.is_(True),
        )
        .values(is_current=False)
    )
    session.execute(
        update(BusinessFieldValue)
        .where(
            BusinessFieldValue.workspace_id == workspace_id,
            BusinessFieldValue.business_id == merged_id,
        )
        .values(business_id=survivor_id)
    )

    survivor.observation_count += merged.observation_count
    survivor.last_seen_at = max(survivor.last_seen_at, merged.last_seen_at)
    survivor.updated_at = now

    merged.status = "merged"
    merged.updated_at = now

    audit = BusinessMerge(
        workspace_id=workspace_id,
        survivor_business_id=survivor_id,
        merged_business_id=merged_id,
        reason=reason,
        merged_by=merged_by,
        created_at=now,
    )
    session.add(audit)
    session.flush()
    return audit
