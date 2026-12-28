"""Tests for P8 authentication, tokens, workspace isolation, API v1, and dashboard UI."""

import uuid
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from app.auth.security import (
    TokenError,
    create_access_token,
    create_refresh_token,
    decode_token,
    hash_api_key,
    hash_password,
    verify_password,
)
from app.core.db import get_db
from app.main import create_app


def _make_client(mock_db: MagicMock | None = None) -> TestClient:
    app = create_app()
    if mock_db is not None:
        app.dependency_overrides[get_db] = lambda: mock_db
    return TestClient(app)


def test_password_hashing_and_verification() -> None:
    hashed = hash_password("StrongPass!123")
    assert hashed.startswith("scrypt$")
    assert verify_password("StrongPass!123", hashed) is True
    assert verify_password("wrong", hashed) is False
    assert len(hash_api_key("gms_test_key")) == 64


def test_token_pair_and_tamper_rejection() -> None:
    access = create_access_token(42, workspace_id="ws-1")
    refresh = create_refresh_token(42, workspace_id="ws-1")

    assert decode_token(access, expected_type="access")["sub"] == 42
    assert decode_token(refresh, expected_type="refresh")["wid"] == "ws-1"

    with pytest.raises(TokenError):
        decode_token(access, expected_type="refresh")
    with pytest.raises(TokenError):
        decode_token(access + "tampered", expected_type="access")


def test_unauthenticated_api_requests_rejected() -> None:
    client = _make_client(MagicMock())
    ws_id = uuid.uuid4()
    for path in (
        "/api/v1/auth/me",
        "/api/v1/workspaces",
        f"/api/v1/leads?workspace_id={ws_id}",
        f"/api/v1/raw-observations?workspace_id={ws_id}",
        f"/api/v1/jobs?workspace_id={ws_id}",
        f"/api/v1/exports/leads.csv?workspace_id={ws_id}",
    ):
        resp = client.get(path)
        assert resp.status_code == 401, f"{path} returned {resp.status_code}"


def test_cross_workspace_access_denied() -> None:
    db = MagicMock()
    db.execute.return_value.scalar_one_or_none.return_value = None  # not a member
    client = _make_client(db)
    token = create_access_token(user_id=99)
    ws_id = uuid.uuid4()

    resp = client.get(
        f"/api/v1/leads?workspace_id={ws_id}",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 403


def test_refresh_token_endpoint() -> None:
    client = _make_client(MagicMock())
    refresh = create_refresh_token(user_id=7)
    resp = client.post("/api/v1/auth/refresh", json={"refresh_token": refresh})
    assert resp.status_code == 200
    body = resp.json()
    assert "access_token" in body
    assert "refresh_token" in body
    assert decode_token(body["access_token"])["sub"] == 7


def test_dashboard_html_routes_and_openapi() -> None:
    client = _make_client(MagicMock())
    for path in (
        "/login",
        "/register",
        "/dashboard",
        "/scraping",
        "/jobs",
        "/raw",
        "/leads",
        "/settings",
        f"/businesses/{uuid.uuid4()}",
    ):
        resp = client.get(path)
        assert resp.status_code == 200
        assert "LeadPulse" in resp.text

    openapi = client.get("/openapi.json")
    assert openapi.status_code == 200
    paths = openapi.json()["paths"]
    assert "/api/v1/auth/register" in paths
    assert "/api/v1/auth/login" in paths
    assert "/api/v1/workspaces" in paths
    assert "/api/v1/scrape" in paths
    assert "/api/v1/leads" in paths
    assert "/api/v1/raw-observations" in paths
    assert "/api/v1/exports/leads.csv" in paths
