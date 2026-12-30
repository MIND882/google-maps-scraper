"""Password hashing (scrypt), API key SHA-256 hashing, and HMAC-signed tokens."""

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any

from app.core.config import get_settings

ACCESS_TOKEN_TTL_SECONDS = 3600  # 1 hour
REFRESH_TOKEN_TTL_SECONDS = 7 * 24 * 3600  # 7 days
# EventSource cannot send an Authorization header, so the live stream uses a short-lived,
# workspace-bound ticket in the query string instead of the long-lived access token. The
# ticket grants read access to one workspace's event stream and nothing else.
STREAM_TICKET_TTL_SECONDS = 300  # 5 minutes


class TokenError(ValueError):
    """Raised when a bearer token is malformed, expired, or has an invalid signature."""


def _secret_key() -> bytes:
    settings = get_settings()
    seed = f"{settings.app_name}:{settings.app_env}:dev-secret-key"
    return hashlib.sha256(seed.encode("utf-8")).digest()


def hash_password(password: str) -> str:
    """Hash a password using salted scrypt."""
    if not password or len(password) < 6:
        raise ValueError("password must be at least 6 characters")
    salt = secrets.token_hex(16)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt.encode("utf-8"),
        n=2**14,
        r=8,
        p=1,
    )
    return f"scrypt${salt}${derived.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a plaintext password against a stored scrypt hash."""
    parts = stored_hash.split("$")
    if len(parts) != 3 or parts[0] != "scrypt":
        return False
    _, salt, expected_hex = parts
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt.encode("utf-8"),
        n=2**14,
        r=8,
        p=1,
    )
    return hmac.compare_digest(derived.hex(), expected_hex)


def hash_api_key(raw_key: str) -> str:
    """Compute SHA-256 hex digest matching existing api_keys.key_hash convention."""
    return hashlib.sha256(raw_key.strip().encode("utf-8")).hexdigest()


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode((text + padding).encode("ascii"))


def _create_token(
    *,
    user_id: int,
    token_type: str,
    ttl_seconds: int,
    workspace_id: str | None = None,
) -> str:
    payload: dict[str, Any] = {
        "sub": user_id,
        "typ": token_type,
        "exp": int(time.time()) + ttl_seconds,
    }
    if workspace_id is not None:
        payload["wid"] = workspace_id
    body = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = hmac.new(_secret_key(), body.encode("ascii"), hashlib.sha256).digest()
    return f"{body}.{_b64url_encode(sig)}"


def create_access_token(user_id: int, *, workspace_id: str | None = None) -> str:
    return _create_token(
        user_id=user_id,
        token_type="access",
        ttl_seconds=ACCESS_TOKEN_TTL_SECONDS,
        workspace_id=workspace_id,
    )


def create_refresh_token(user_id: int, *, workspace_id: str | None = None) -> str:
    return _create_token(
        user_id=user_id,
        token_type="refresh",
        ttl_seconds=REFRESH_TOKEN_TTL_SECONDS,
        workspace_id=workspace_id,
    )


def create_stream_ticket(user_id: int, *, workspace_id: str, ttl_seconds: int) -> str:
    """Mint the read-only credential accepted by ``GET /monitor/.../events``."""
    return _create_token(
        user_id=user_id,
        token_type="stream",
        ttl_seconds=ttl_seconds,
        workspace_id=workspace_id,
    )


def decode_token(token: str, *, expected_type: str = "access") -> dict[str, Any]:
    parts = token.strip().split(".")
    if len(parts) != 2:
        raise TokenError("malformed token")
    body, sig_b64 = parts
    expected_sig = _b64url_encode(
        hmac.new(_secret_key(), body.encode("ascii"), hashlib.sha256).digest()
    )
    if not hmac.compare_digest(sig_b64, expected_sig):
        raise TokenError("invalid token signature")
    try:
        payload = json.loads(_b64url_decode(body).decode("utf-8"))
    except Exception as exc:
        raise TokenError("invalid token payload") from exc
    if not isinstance(payload, dict):
        raise TokenError("invalid token payload")
    if payload.get("typ") != expected_type:
        raise TokenError(f"expected {expected_type} token")
    if int(payload.get("exp", 0)) < int(time.time()):
        raise TokenError("token expired")
    return payload
