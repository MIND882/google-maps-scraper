"""Unit tests for configuration and structured logging."""

from app.core.config import Settings
from app.core.logging import configure_logging, get_logger


def test_default_settings(monkeypatch) -> None:
    for key in ("APP_NAME", "APP_ENV", "APP_PORT", "LOG_LEVEL", "RAW_RETENTION_DAYS"):
        monkeypatch.delenv(key, raising=False)

    settings = Settings(_env_file=None)
    assert settings.app_name == "business-lead-intelligence"
    assert settings.app_env == "development"
    assert settings.app_port == 8000
    assert settings.log_level == "INFO"
    assert settings.raw_retention_days is None


def test_settings_from_env(monkeypatch) -> None:
    monkeypatch.setenv("APP_NAME", "custom-lead-platform")
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("APP_PORT", "9000")
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("LOG_JSON", "true")
    monkeypatch.setenv("RAW_RETENTION_DAYS", "365")

    settings = Settings(_env_file=None)
    assert settings.app_name == "custom-lead-platform"
    assert settings.app_env == "production"
    assert settings.app_port == 9000
    assert settings.log_level == "DEBUG"
    assert settings.log_json is True
    assert settings.raw_retention_days == 365


def test_configure_logging_json_emits_log(capsys) -> None:
    configure_logging(level="INFO", json_logs=True)
    logger = get_logger("test")
    logger.info("hello_world", key="value")
    out = capsys.readouterr().out
    assert "hello_world" in out
    assert "value" in out
