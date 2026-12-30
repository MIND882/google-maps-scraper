"""Guard the Docker browser setup against silent regression.

Browser Mode failed in the field because the image ran ``pip install .`` (no
``[scraping]`` extra) and never downloaded Chromium. Those are one-line edits that are
easy to undo by accident, so they are asserted here.
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = (ROOT / "Dockerfile").read_text(encoding="utf-8")
PYPROJECT = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
COMPOSE = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")


def test_image_installs_the_scraping_extra() -> None:
    assert 'pip install ".[scraping]"' in DOCKERFILE
    assert "\npip install .\n" not in DOCKERFILE  # the old, browser-less install


def test_image_installs_chromium_with_os_dependencies() -> None:
    assert "playwright install" in DOCKERFILE
    assert "--with-deps" in DOCKERFILE
    assert "chromium" in DOCKERFILE


def test_browser_path_is_shared_between_build_and_runtime() -> None:
    assert "PLAYWRIGHT_BROWSERS_PATH" in DOCKERFILE


def test_build_fails_if_the_browser_cannot_launch() -> None:
    # A build-time self-check is what guarantees a rebuilt image really works.
    assert "browser_selfcheck.py" in DOCKERFILE
    assert "RUN python" in DOCKERFILE


def test_playwright_version_is_pinned_for_reproducible_builds() -> None:
    assert '"playwright==1.66.1"' in PYPROJECT
    # A floating range would let a rebuild pair the driver with a different browser.
    assert "playwright>=" not in PYPROJECT
    assert "playwright<" not in PYPROJECT


def test_scripts_ship_with_the_image() -> None:
    assert "COPY scripts ./scripts" in DOCKERFILE
    for name in ("browser_selfcheck.py", "scrape_mode_smoke.py", "docker_scrape_smoke.sh"):
        assert (ROOT / "scripts" / name).exists(), f"missing scripts/{name}"


def test_docker_compose_remains_untouched_by_browser_support() -> None:
    # Requirement: this fix must not alter compose or the PostgreSQL volume config.
    assert "playwright" not in COMPOSE.lower()
    assert "postgres_data" in COMPOSE
    assert "command:" not in COMPOSE  # no worker/command changes smuggled in
