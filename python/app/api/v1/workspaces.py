"""Workspace and membership management endpoints."""

import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.deps import AuthContext, get_auth_context, require_role, require_workspace_access
from app.core.db import get_db
from app.models.tenant import Workspace, WorkspaceMember

router = APIRouter(prefix="/workspaces", tags=["workspaces"])


class CreateWorkspaceRequest(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    slug: str = Field(min_length=2, max_length=80, pattern=r"^[a-z0-9-]+$")


class WorkspaceResponse(BaseModel):
    id: uuid.UUID
    name: str
    slug: str
    status: str


class AddMemberRequest(BaseModel):
    user_id: int
    role: str = Field(default="member", pattern=r"^(owner|admin|member|viewer)$")


class MemberResponse(BaseModel):
    workspace_id: uuid.UUID
    user_id: int
    role: str


@router.post("", response_model=WorkspaceResponse, status_code=status.HTTP_201_CREATED)
def create_workspace(
    body: CreateWorkspaceRequest,
    auth: AuthContext = Depends(get_auth_context),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
) -> WorkspaceResponse:
    existing = db.execute(select(Workspace).where(Workspace.slug == body.slug)).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="workspace slug already exists",
        )
    ws = Workspace(name=body.name.strip(), slug=body.slug, owner_user_id=auth.user_id)
    db.add(ws)
    db.flush()
    db.add(WorkspaceMember(workspace_id=ws.id, user_id=auth.user_id, role="owner"))
    db.commit()
    db.refresh(ws)
    return WorkspaceResponse(id=ws.id, name=ws.name, slug=ws.slug, status=ws.status)


@router.get("", response_model=list[WorkspaceResponse])
def list_workspaces(
    auth: AuthContext = Depends(get_auth_context),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
) -> list[WorkspaceResponse]:
    rows = db.execute(
        select(Workspace)
        .join(WorkspaceMember, WorkspaceMember.workspace_id == Workspace.id)
        .where(
            WorkspaceMember.user_id == auth.user_id,
            Workspace.deleted_at.is_(None),
        )
        .order_by(Workspace.created_at.desc())
    ).scalars()
    return [WorkspaceResponse(id=w.id, name=w.name, slug=w.slug, status=w.status) for w in rows]


@router.post(
    "/{workspace_id}/members",
    response_model=MemberResponse,
    status_code=status.HTTP_201_CREATED,
)
def add_member(
    workspace_id: uuid.UUID,
    body: AddMemberRequest,
    auth: AuthContext = Depends(get_auth_context),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
) -> MemberResponse:
    actor = require_workspace_access(workspace_id, auth, db)
    require_role(actor, "admin")
    member = WorkspaceMember(workspace_id=workspace_id, user_id=body.user_id, role=body.role)
    db.add(member)
    db.commit()
    return MemberResponse(workspace_id=workspace_id, user_id=body.user_id, role=body.role)


@router.get("/{workspace_id}/members", response_model=list[MemberResponse])
def list_members(
    workspace_id: uuid.UUID,
    auth: AuthContext = Depends(get_auth_context),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
) -> list[MemberResponse]:
    require_workspace_access(workspace_id, auth, db)
    rows = db.execute(
        select(WorkspaceMember).where(WorkspaceMember.workspace_id == workspace_id)
    ).scalars()
    return [
        MemberResponse(workspace_id=m.workspace_id, user_id=m.user_id, role=m.role) for m in rows
    ]
