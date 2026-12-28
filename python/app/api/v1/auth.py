"""Authentication and user profile endpoints."""

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.deps import AuthContext, get_auth_context
from app.auth.security import (
    TokenError,
    create_access_token,
    create_refresh_token,
    decode_token,
    hash_password,
    verify_password,
)
from app.core.db import get_db
from app.models.tenant import User

router = APIRouter(prefix="/auth", tags=["auth"])


class AuthCredentials(BaseModel):
    username: str = Field(min_length=3, max_length=120)
    password: str = Field(min_length=6, max_length=256)


class TokenPairResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"


class RefreshRequest(BaseModel):
    refresh_token: str


class UserProfileResponse(BaseModel):
    id: int
    username: str
    totp_enabled: bool


@router.post("/register", response_model=TokenPairResponse, status_code=status.HTTP_201_CREATED)
def register(body: AuthCredentials, db: Session = Depends(get_db)) -> TokenPairResponse:  # noqa: B008
    existing = db.execute(
        select(User).where(User.username == body.username.strip())
    ).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="username already registered",
        )
    user = User(username=body.username.strip(), password_hash=hash_password(body.password))
    db.add(user)
    db.commit()
    db.refresh(user)
    return TokenPairResponse(
        access_token=create_access_token(user.id),
        refresh_token=create_refresh_token(user.id),
    )


@router.post("/login", response_model=TokenPairResponse)
def login(body: AuthCredentials, db: Session = Depends(get_db)) -> TokenPairResponse:  # noqa: B008
    user = db.execute(
        select(User).where(User.username == body.username.strip())
    ).scalar_one_or_none()
    if user is None or not verify_password(body.password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid username or password",
        )
    return TokenPairResponse(
        access_token=create_access_token(user.id),
        refresh_token=create_refresh_token(user.id),
    )


@router.post("/refresh", response_model=TokenPairResponse)
def refresh(body: RefreshRequest) -> TokenPairResponse:
    try:
        payload = decode_token(body.refresh_token, expected_type="refresh")
    except TokenError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(exc),
        ) from exc
    user_id = int(payload["sub"])
    wid = payload.get("wid")
    return TokenPairResponse(
        access_token=create_access_token(user_id, workspace_id=wid),
        refresh_token=create_refresh_token(user_id, workspace_id=wid),
    )


@router.get("/me", response_model=UserProfileResponse)
def get_me(
    auth: AuthContext = Depends(get_auth_context),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
) -> UserProfileResponse:
    user = db.get(User, auth.user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="user not found")
    return UserProfileResponse(id=user.id, username=user.username, totp_enabled=user.totp_enabled)
