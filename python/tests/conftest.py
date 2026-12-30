"""Shared pytest configuration."""

import pytest

from app.core.logging import configure_logging


@pytest.fixture(autouse=True)
def _live_logging_sink():
    """Give every test a usable logging sink.

    ``configure_logging`` rewires the *process-global* structlog configuration, so a test that
    configures it while ``capsys`` owns stdout leaves the global logger pointing at a file object
    that pytest closes when that test ends. The next test that logs then dies with
    ``ValueError: I/O operation on closed file`` — a pure ordering artefact, never a production
    condition, but one that would otherwise make unrelated test modules fail each other.
    """
    configure_logging(level="INFO", json_logs=False)
    yield
