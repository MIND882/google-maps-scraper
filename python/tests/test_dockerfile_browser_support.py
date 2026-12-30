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


def _first_line_index(lines: list[str], needle: str) -> int | None:
    for index, line in enumerate(lines):
        if needle in line:
            return index
    return None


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


def test_libatomic_is_installed_before_any_playwright_command() -> None:
    """The Mac Docker build failed here: the bundled Node driver NEEDs libatomic.so.1,
    which python:3.12-slim does not ship, and --with-deps cannot self-heal it because it
    execs that very driver to compute its apt package list."""
    lines = DOCKERFILE.splitlines()
    apt = _first_line_index(lines, "libatomic1")
    assert apt is not None, "Dockerfile must apt-get install libatomic1"
    for needle in ("playwright install", "browser_selfcheck.py", "playwright_preflight.py"):
        seen = _first_line_index(lines, needle)
        assert seen is not None, f"Dockerfile missing {needle}"
        assert apt < seen, f"libatomic1 must be installed before: {needle}"


def test_driver_needs_are_covered_and_apt_is_run_correctly() -> None:
    assert "libstdc++6" in DOCKERFILE          # also a driver NEEDED entry
    assert "DEBIAN_FRONTEND=noninteractive" in DOCKERFILE
    assert "--no-install-recommends" in DOCKERFILE
    assert "rm -rf /var/lib/apt/lists/*" in DOCKERFILE
    # The browser layer needs apt lists refreshed in-layer (lists were removed earlier).
    install = DOCKERFILE.split("playwright install")[0].splitlines()
    assert any("apt-get update" in line for line in install[-4:])


def test_driver_preflight_runs_during_the_build() -> None:
    assert "playwright_preflight.py" in DOCKERFILE
    assert (ROOT / "scripts" / "playwright_preflight.py").exists()


def test_browser_selfcheck_is_still_gated_at_build_time() -> None:
    assert "RUN python ./scripts/browser_selfcheck.py" in DOCKERFILE


def _layer_index(needle: str) -> int:
    """Line number of the first Dockerfile line containing ``needle`` (fail if absent)."""
    for index, line in enumerate(DOCKERFILE.splitlines()):
        if needle in line:
            return index
    raise AssertionError(f"Dockerfile no longer contains: {needle}")


def test_app_package_is_copied_before_the_build_self_check() -> None:
    """The self-check imports app.scraping.browser, so that layer must already exist.

    The Mac build failed with `SELF-CHECK FAIL: ... No module named 'app'` because
    `RUN python ./scripts/browser_selfcheck.py` preceded `COPY app ./app`.
    """
    copy_app = _layer_index("COPY app ./app")
    self_check = _layer_index("RUN python ./scripts/browser_selfcheck.py")
    assert copy_app < self_check, (
        f"COPY app ./app (line {copy_app}) must precede the browser self-check "
        f"(line {self_check}): the check imports app.scraping.browser"
    )


def test_pythonpath_is_set_so_scripts_import_app_regardless_of_cwd() -> None:
    assert "PYTHONPATH=/app" in DOCKERFILE


def test_scripts_are_available_before_the_preflight_and_self_check() -> None:
    copy_scripts = _layer_index("COPY scripts ./scripts")
    assert copy_scripts < _layer_index("RUN python ./scripts/playwright_preflight.py")
    assert copy_scripts < _layer_index("RUN python ./scripts/browser_selfcheck.py")


def test_selfcheck_separates_app_import_failure_from_browser_failure() -> None:
    """A build-context problem must not be misreported as a Playwright failure."""
    source = (ROOT / "scripts" / "browser_selfcheck.py").read_text(encoding="utf-8")
    assert "application package not importable" in source
    assert "7" in source  # dedicated exit code
    # The app import must happen before sync_playwright(), not inside the session block.
    assert source.index("from app.scraping import browser") < source.index(
        "from playwright.sync_api import sync_playwright"
    )


def test_docker_compose_remains_untouched_by_browser_support() -> None:
    # Requirement: this fix must not alter compose or the PostgreSQL volume config.
    assert "playwright" not in COMPOSE.lower()
    assert "postgres_data" in COMPOSE
    assert "command:" not in COMPOSE  # no worker/command changes smuggled in
