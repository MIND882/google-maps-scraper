"""Authentication, signed tokens, API keys, and workspace-scoped authorization."""

from app.auth.deps import AuthContext, get_auth_context, require_role, require_workspace_access
from app.auth.security import (
    TokenError,
    create_access_token,
    create_refresh_token,
    decode_token,
    hash_api_key,
    hash_password,
    verify_password,
)

__all__ = [
    "AuthContext",
    "TokenError",
    "create_access_token",
    "create_refresh_token",
    "decode_token",
    "get_auth_context",
    "hash_api_key",
    "hash_password",
    "require_role",
    "require_workspace_access",
    "verify_password",
]
