"""Tests for FastAPI startup and health check endpoints."""

from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app


def test_health_endpoints_return_ok() -> None:
    cfg = Settings(
        _env_file=None,
        app_name="lead-intelligence-test",
        app_env="test",
        log_json=False,
    )
    app = create_app(settings=cfg)

    with TestClient(app) as client:
        for path in ("/health", "/api/v1/health"):
            response = client.get(path)
            assert response.status_code == 200
            assert response.json() == {
                "status": "ok",
                "service": "lead-intelligence-test",
                "environment": "test",
            }
