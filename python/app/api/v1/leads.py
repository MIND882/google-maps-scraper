"""Qualified leads, raw observations, business detail, and CSV export endpoints."""

import csv
import io
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.deps import AuthContext, get_auth_context, require_workspace_access
from app.core.db import get_db
from app.models.business import Business, BusinessFieldValue
from app.models.enrichment import EnrichmentRecord, VerificationEvent
from app.models.raw import RawObservation
from app.models.scoring import LeadScore

router = APIRouter(tags=["leads"])


class LeadSummary(BaseModel):
    id: uuid.UUID
    canonical_name: str
    primary_category: str | None
    city: str | None
    phone_normalized: str | None
    website_normalized: str | None
    score: float | None = None
    grade: str | None = None


class RawObservationResponse(BaseModel):
    id: uuid.UUID
    business_id: uuid.UUID | None
    source: str
    search_query: str
    ingestion_status: str
    raw_payload: dict[str, Any]


@router.get("/leads", response_model=list[LeadSummary])
def list_leads(
    workspace_id: uuid.UUID,
    search: str | None = None,
    city: str | None = None,
    category: str | None = None,
    min_score: float | None = Query(default=None, ge=0, le=100),
    sort: str = Query(default="name", pattern=r"^(name|created_at)$"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    auth: AuthContext = Depends(get_auth_context),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
) -> list[LeadSummary]:
    require_workspace_access(workspace_id, auth, db)
    stmt = select(Business).where(
        Business.workspace_id == workspace_id,
        Business.status == "active",
        Business.deleted_at.is_(None),
    )
    if search:
        stmt = stmt.where(Business.normalized_name.contains(search.strip().lower()))
    if city:
        stmt = stmt.where(Business.city == city.strip())
    if category:
        stmt = stmt.where(Business.primary_category == category.strip())

    stmt = stmt.order_by(
        Business.created_at.desc() if sort == "created_at" else Business.canonical_name.asc()
    )
    businesses = list(db.execute(stmt.limit(limit).offset(offset)).scalars())

    results: list[LeadSummary] = []
    for biz in businesses:
        current_score = db.execute(
            select(LeadScore).where(
                LeadScore.workspace_id == workspace_id,
                LeadScore.business_id == biz.id,
                LeadScore.is_current.is_(True),
            )
        ).scalar_one_or_none()
        score_val = float(current_score.score) if current_score else None
        if min_score is not None and (score_val is None or score_val < min_score):
            continue
        results.append(
            LeadSummary(
                id=biz.id,
                canonical_name=biz.canonical_name,
                primary_category=biz.primary_category,
                city=biz.city,
                phone_normalized=biz.phone_normalized,
                website_normalized=biz.website_normalized,
                score=score_val,
                grade=current_score.grade if current_score else None,
            )
        )
    return results


@router.get("/leads/{business_id}")
def get_lead_detail(
    business_id: uuid.UUID,
    workspace_id: uuid.UUID,
    auth: AuthContext = Depends(get_auth_context),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
) -> dict[str, Any]:
    require_workspace_access(workspace_id, auth, db)
    biz = db.execute(
        select(Business).where(
            Business.id == business_id,
            Business.workspace_id == workspace_id,
            Business.deleted_at.is_(None),
        )
    ).scalar_one_or_none()
    if biz is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="lead not found")

    enrichments = list(
        db.execute(
            select(EnrichmentRecord).where(
                EnrichmentRecord.workspace_id == workspace_id,
                EnrichmentRecord.business_id == business_id,
            )
        ).scalars()
    )
    verifications = list(
        db.execute(
            select(VerificationEvent).where(
                VerificationEvent.workspace_id == workspace_id,
                VerificationEvent.business_id == business_id,
            )
        ).scalars()
    )
    field_values = list(
        db.execute(
            select(BusinessFieldValue).where(
                BusinessFieldValue.workspace_id == workspace_id,
                BusinessFieldValue.business_id == business_id,
            )
        ).scalars()
    )
    score = db.execute(
        select(LeadScore).where(
            LeadScore.workspace_id == workspace_id,
            LeadScore.business_id == business_id,
            LeadScore.is_current.is_(True),
        )
    ).scalar_one_or_none()

    return {
        "id": str(biz.id),
        "canonical_name": biz.canonical_name,
        "primary_category": biz.primary_category,
        "categories": biz.categories,
        "city": biz.city,
        "phone_normalized": biz.phone_normalized,
        "website_normalized": biz.website_normalized,
        "score": (
            {
                "score": float(score.score),
                "grade": score.grade,
                "factors": score.factors,
            }
            if score
            else None
        ),
        "enrichment_records": [
            {
                "field_name": e.field_name,
                "field_value": e.field_value,
                "verification_status": e.verification_status,
                "source_url": e.source_url,
            }
            for e in enrichments
        ],
        "verification_events": [
            {
                "field_name": v.field_name,
                "field_value": v.field_value,
                "result": v.result,
                "detail": v.detail,
            }
            for v in verifications
        ],
        "provenance": [
            {
                "field_name": fv.field_name,
                "field_value": fv.field_value,
                "source_type": fv.source_type,
                "is_current": fv.is_current,
            }
            for fv in field_values
        ],
    }


@router.get("/raw-observations", response_model=list[RawObservationResponse])
def list_raw_observations(
    workspace_id: uuid.UUID,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    auth: AuthContext = Depends(get_auth_context),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
) -> list[RawObservationResponse]:
    require_workspace_access(workspace_id, auth, db)
    rows = db.execute(
        select(RawObservation)
        .where(RawObservation.workspace_id == workspace_id)
        .order_by(RawObservation.ingested_at.desc())
        .limit(limit)
        .offset(offset)
    ).scalars()
    return [
        RawObservationResponse(
            id=r.id,
            business_id=r.business_id,
            source=r.source,
            search_query=r.search_query,
            ingestion_status=r.ingestion_status,
            raw_payload=r.raw_payload,
        )
        for r in rows
    ]


@router.get("/exports/leads.csv")
def export_leads_csv(
    workspace_id: uuid.UUID,
    auth: AuthContext = Depends(get_auth_context),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
) -> StreamingResponse:
    require_workspace_access(workspace_id, auth, db)
    businesses = db.execute(
        select(Business)
        .where(
            Business.workspace_id == workspace_id,
            Business.status == "active",
            Business.deleted_at.is_(None),
        )
        .order_by(Business.canonical_name.asc())
    ).scalars()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["id", "name", "category", "city", "phone", "website"])
    for biz in businesses:
        writer.writerow(
            [
                str(biz.id),
                biz.canonical_name,
                biz.primary_category or "",
                biz.city or "",
                biz.phone_normalized or "",
                biz.website_normalized or "",
            ]
        )
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="leads.csv"'},
    )
