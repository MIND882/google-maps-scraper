"""FastAPI authentication and workspace authorization dependencies."""

import uuid
from dataclasses import dataclass

from fastapi import Depends, Header, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.security import TokenError, decode_token, hash_api_key
from app.core.db import get_db
from app.models.tenant import APIKey, WorkspaceMember

ROLE_ORDER = {"viewer": 1, "member": 2, "admin": 3, "owner": 4}


@dataclass(frozen=True, slots=True)
class AuthContext:
    user_id: int
    workspace_id: uuid.UUID | None = None
    api_key_id: int | None = None
    role: str | None = None


def get_auth_context(
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
    x_workspace_id: str | None = Header(default=None),
    db: Session = Depends(get_db),  # noqa: B008
) -> AuthContext:
    """Authenticate via Bearer access token or X-API-Key header."""
    if x_api_key:
        key_hash = hash_api_key(x_api_key)
        api_key = db.execute(
            select(APIKey).where(
                APIKey.key_hash == key_hash,
                APIKey.revoked_at.is_(None),
            )
        ).scalar_one_or_none()
        if api_key is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="invalid or revoked API key",
            )
        return AuthContext(
            user_id=api_key.user_id,
            workspace_id=api_key.workspace_id,
            api_key_id=api_key.id,
            role="member",
        )

    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
        try:
            payload = decode_token(token, expected_type="access")
        except TokenError as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=str(exc),
            ) from exc
        ws_raw = x_workspace_id or payload.get("wid")
        ws_uuid: uuid.UUID | None = None
        if ws_raw:
            try:
                ws_uuid = uuid.UUID(str(ws_raw))
            except ValueError as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="invalid workspace id",
                ) from exc
        return AuthContext(user_id=int(payload["sub"]), workspace_id=ws_uuid)

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="authentication required",
    )


def require_workspace_access(
    workspace_id: uuid.UUID,
    auth: AuthContext,
    db: Session,
) -> WorkspaceMember:
    """Verify the authenticated user is a member of ``workspace_id``."""
    if auth.api_key_id is not None and auth.workspace_id is not None:
        if auth.workspace_id != workspace_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="API key is not scoped to this workspace",
            )
    member = db.execute(
        select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.user_id == auth.user_id,
        )
    ).scalar_one_or_none()
    if member is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="workspace access denied",
        )
    return member


def require_role(member: WorkspaceMember, min_role: str) -> None:
    """Enforce minimum workspace role."""
    if ROLE_ORDER.get(member.role, 0) < ROLE_ORDER.get(min_role, 99):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"requires at least '{min_role}' role",
        )
