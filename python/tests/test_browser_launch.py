"""Tests for container-safe Chromium launching (Playwright/Docker fix).

No real browser is required: the launch path is exercised against a fake Playwright
session, which proves the *call sites* pass the container-safe arguments. Actual launch
verification happens in Docker via scripts/browser_selfcheck.py (build-time) and
scripts/docker_scrape_smoke.sh.
"""

import sys
import types
from typing import Any

import pytest

from app.core.config import Settings
from app.scraping import browser as bw


@pytest.fixture
def cfg(monkeypatch: pytest.MonkeyPatch):
    """Let a test pin browser settings without touching the environment."""

    def apply(**values: Any) -> None:
        defaults: dict[str, Any] = {
            "browser_headless": True,
            "browser_no_sandbox": None,
            "browser_disable_dev_shm": True,
            "browser_executable_path": None,
            "browser_launch_timeout_ms": 60_000,
        }
        defaults.update(values)
        settings = Settings(_env_file=None, **defaults)
        monkeypatch.setattr(bw, "get_settings", lambda: settings)

    return apply


# --------------------------------------------------------------------------- #
# argument construction
# --------------------------------------------------------------------------- #


def test_default_args_include_dev_shm_and_hydration_flags(cfg: Any) -> None:
    cfg(browser_no_sandbox=False)
    monkey = bw.chromium_launch_args()
    assert "--disable-dev-shm-usage" in monkey
    assert "--no-sandbox" not in monkey
    assert "--no-first-run" in monkey and "--disable-gpu" in monkey


def test_root_implies_no_sandbox(cfg: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg(browser_no_sandbox=None)
    monkeypatch.setattr(bw, "running_as_root", lambda: True)
    monkeypatch.setattr(bw, "in_container", lambda: False)
    assert "--no-sandbox" in bw.chromium_launch_args()


def test_container_implies_no_sandbox(cfg: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg(browser_no_sandbox=None)
    monkeypatch.setattr(bw, "running_as_root", lambda: False)
    monkeypatch.setattr(bw, "in_container", lambda: True)
    assert "--no-sandbox" in bw.chromium_launch_args()


def test_sandbox_kept_when_neither_root_nor_container(
    cfg: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg(browser_no_sandbox=None)
    monkeypatch.setattr(bw, "running_as_root", lambda: False)
    monkeypatch.setattr(bw, "in_container", lambda: False)
    assert "--no-sandbox" not in bw.chromium_launch_args()


def test_explicit_override_beats_autodetection(cfg: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg(browser_no_sandbox=False)
    monkeypatch.setattr(bw, "running_as_root", lambda: True)
    assert "--no-sandbox" not in bw.chromium_launch_args()


def test_dev_shm_flag_can_be_disabled(cfg: Any) -> None:
    cfg(browser_no_sandbox=False, browser_disable_dev_shm=False)
    assert "--disable-dev-shm-usage" not in bw.chromium_launch_args()


# --------------------------------------------------------------------------- #
# error classification (the diagnostics the operator actually sees)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("message", "cause"),
    [
        ("ModuleNotFoundError: No module named 'playwright'", "playwright_not_installed"),
        (
            "browserType.launch: Executable doesn't exist at /ms-playwright/chromium-1260/…",
            "browser_not_installed",
        ),
        (
            "error while loading shared libraries: libnss3.so: cannot open shared object file",
            "missing_os_libraries",
        ),
        (
            "playwright/driver/node: error while loading shared libraries: libatomic.so.1: "
            "cannot open shared object file",
            "node_driver_unusable",
        ),
        ("Running as root without --no-sandbox is not supported", "sandbox_denied"),
        ("Target page, context or browser has been closed", "browser_crashed"),
        ("page.goto: Timeout 30000ms exceeded", "launch_timeout"),
        ("something unrecognised", "unknown"),
    ],
)
def test_launch_errors_are_classified(message: str, cause: str) -> None:
    assert bw.classify_launch_error(message)[0] == cause


def test_classification_hints_are_actionable() -> None:
    assert "pip install" in bw.classify_launch_error("No module named 'playwright'")[1]
    assert "playwright install" in bw.classify_launch_error("Executable doesn't exist")[1]
    assert "shm-size" in bw.classify_launch_error("browser crashed with SIGBUS")[1]
    # The libatomic bootstrap failure must name the exact apt package.
    cause, hint = bw.classify_launch_error(
        "playwright/driver/node: error while loading shared libraries: libatomic.so.1"
    )
    assert cause == "node_driver_unusable"
    assert "libatomic1" in hint and "BEFORE" in hint


def test_missing_package_error_carries_cause() -> None:
    err = bw.missing_package_error()
    assert err.cause == "playwright_not_installed"
    assert "[scraping]" in err.hint


# --------------------------------------------------------------------------- #
# the real call path, driven by a fake Playwright session
# --------------------------------------------------------------------------- #


class FakeLocator:
    def __init__(self, hrefs: list[str] | None = None, count: int = 0) -> None:
        self._hrefs = hrefs or []
        self._count = count

    def count(self) -> int:
        return len(self._hrefs) if self._hrefs else self._count

    def nth(self, index: int) -> "FakeLocator":
        self._index = index
        return self

    def get_attribute(self, name: str) -> str | None:
        return self._hrefs[self._index] if name == "href" else None

    def evaluate(self, script: str) -> None:
        return None


class FakePage:
    def __init__(self, hrefs: list[str]) -> None:
        self._hrefs = hrefs
        self.goto_calls: list[dict[str, Any]] = []
        self.evaluated: list[str] = []
        self.url = "https://www.google.com/maps/search/dentist"
        self.reloads = 0

    def goto(self, url: str, **kwargs: Any) -> None:
        self.goto_calls.append({"url": url, **kwargs})

    def title(self) -> str:
        return "Google Maps"

    def content(self) -> str:
        # Contains role="feed" so the flow treats the page as a real results page.
        return '<html><body><div role="feed">' + "".join(
            f'<div jsaction="click:x"><a href="{h}">t</a></div>' for h in self._hrefs
        ) + "</div></body></html>"

    def wait_for_selector(self, selector: str, **kwargs: Any) -> Any:
        return object()

    def wait_for_function(self, script: str, **kwargs: Any) -> Any:
        return FakeHandle(None)

    def wait_for_load_state(self, state: str, **kwargs: Any) -> None:
        return None

    def wait_for_timeout(self, ms: int) -> None:
        return None

    def reload(self, **kwargs: Any) -> None:
        self.reloads += 1

    def close(self) -> None:
        return None

    def locator(self, selector: str) -> FakeLocator:
        # kept for the scroll-loop path; feeds are reported as present by content()
        if selector.endswith("> a"):
            return FakeLocator(hrefs=self._hrefs)
        return FakeLocator(count=0)  # no feed element -> loop breaks

    def evaluate(self, script: str) -> Any:
        self.evaluated.append(script)
        return ""

    def query_selector(self, selector: str) -> Any:
        return None


class FakeContext:
    def __init__(self, page: FakePage) -> None:
        self.page = page
        self.kwargs: dict[str, Any] = {}
        self.closed = 0

    def new_page(self) -> FakePage:
        return self.page

    def close(self) -> None:
        self.closed += 1


class FakeHandle:
    def __init__(self, value: Any) -> None:
        self._value = value

    def json_value(self) -> Any:
        return self._value


class FakeBrowser:
    def __init__(self, page: FakePage) -> None:
        self.page = page
        self.closed = 0
        self.version = "161.0.8219.4"
        self.contexts: list[FakeContext] = []

    def new_page(self) -> FakePage:
        return self.page

    def new_context(self, **kwargs: Any) -> FakeContext:
        ctx = FakeContext(self.page)
        ctx.kwargs = kwargs
        self.contexts.append(ctx)
        return ctx

    def close(self) -> None:
        self.closed += 1


class FakeBrowserType:
    def __init__(self, page: FakePage, error: Exception | None = None) -> None:
        self.page = page
        self.error = error
        self.launch_kwargs: list[dict[str, Any]] = []
        self.executable_path = "/ms-playwright/chromium-1260/chrome-linux64/chrome"

    def launch(self, **kwargs: Any) -> FakeBrowser:
        self.launch_kwargs.append(kwargs)
        if self.error is not None:
            raise self.error
        return FakeBrowser(self.page)


class FakePlaywright:
    def __init__(self, browser_type: FakeBrowserType) -> None:
        self.chromium = browser_type

    def __enter__(self) -> "FakePlaywright":
        return self

    def __exit__(self, *exc: Any) -> bool:
        return False


@pytest.fixture
def fake_playwright(monkeypatch: pytest.MonkeyPatch) -> FakeBrowserType:
    hrefs = ["/maps/place/A", "/maps/place/B", "not-a-place"]
    browser_type = FakeBrowserType(FakePage(hrefs))
    module = types.ModuleType("playwright.sync_api")
    module.sync_playwright = lambda: FakePlaywright(browser_type)  # type: ignore[attr-defined]
    package = types.ModuleType("playwright")
    package.sync_api = module  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "playwright", package)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", module)
    return browser_type


def test_search_mode_launches_with_container_safe_args(cfg: Any, fake_playwright: Any) -> None:
    from app.scraping.jobs.search_browser import discover_place_links
    from app.scraping.schemas import ScrapeJobSpec

    cfg(browser_no_sandbox=True)
    spec = ScrapeJobSpec(workspace_id="0" * 32, keyword="dentist mumbai", max_depth=1)
    links = discover_place_links(spec)

    assert links == ["/maps/place/A", "/maps/place/B"]
    kwargs = fake_playwright.launch_kwargs[0]
    assert "--no-sandbox" in kwargs["args"]
    assert "--disable-dev-shm-usage" in kwargs["args"]
    assert kwargs["headless"] is True
    assert kwargs["timeout"] == 60_000


def test_place_mode_uses_the_same_launch_helper(cfg: Any, fake_playwright: Any) -> None:
    from app.scraping.jobs.place_browser import extract_place_from_page

    cfg(browser_no_sandbox=True, browser_executable_path="/usr/bin/chromium")
    entry = extract_place_from_page("https://maps/place/X", search_query="dentist")

    assert entry is None  # fake returns no APP_INITIALIZATION_STATE payload
    kwargs = fake_playwright.launch_kwargs[0]
    assert "--no-sandbox" in kwargs["args"]
    assert kwargs["executable_path"] == "/usr/bin/chromium"


def test_launch_failure_becomes_actionable_error(cfg: Any, fake_playwright: Any) -> None:
    fake_playwright.error = RuntimeError(
        "browserType.launch: Executable doesn't exist at /ms-playwright/chromium-1260/…"
    )
    from app.scraping.jobs.search_browser import discover_place_links
    from app.scraping.schemas import ScrapeJobSpec

    cfg(browser_no_sandbox=True)
    with pytest.raises(bw.BrowserUnavailableError) as excinfo:
        discover_place_links(ScrapeJobSpec(workspace_id="0" * 32, keyword="x"))
    assert excinfo.value.cause == "browser_not_installed"
    assert "playwright install" in excinfo.value.hint


@pytest.fixture
def without_playwright(monkeypatch: pytest.MonkeyPatch):
    """Simulate an image built without the optional [scraping] extra.

    A ``None`` entry in sys.modules makes any ``import playwright`` raise ImportError,
    and dropping the cached app.scraping modules forces the real import path to run.
    """
    import importlib

    monkeypatch.setitem(sys.modules, "playwright", None)

    def load(module_name: str) -> Any:
        # Drop cached app modules so their real import statements execute under the block.
        for cached in [
            m
            for m in list(sys.modules)
            if m.startswith("app.scraping") or m.startswith("app.workers")
        ]:
            monkeypatch.delitem(sys.modules, cached)
        return importlib.import_module(module_name)

    return load


def test_fast_mode_imports_without_playwright(without_playwright: Any) -> None:
    """Requirement 5: Fast Mode (HTTPX) must work even where Playwright is absent."""
    search_fast = without_playwright("app.scraping.jobs.search_fast")
    assert callable(search_fast.run_fast_search)

    tasks = without_playwright("app.workers.scrape_tasks")
    assert callable(tasks.execute_scrape_job)

    schemas = without_playwright("app.scraping.schemas")
    assert schemas.ScrapeJobSpec is not None


def test_launch_module_imports_without_playwright(without_playwright: Any) -> None:
    """app.scraping.browser is imported by browser jobs; it must not need Playwright."""
    module = without_playwright("app.scraping.browser")
    assert callable(module.launch_chromium)
    assert callable(module.chromium_launch_args)
    assert "playwright" not in getattr(module, "__dict__", {})


def test_browser_jobs_import_without_playwright_and_fail_actionably(
    without_playwright: Any,
) -> None:
    """Import succeeds; only calling browser mode raises the classified error."""
    search_browser = without_playwright("app.scraping.jobs.search_browser")
    from app.scraping.schemas import ScrapeJobSpec

    # The reload above produced a fresh module object; take the error class from it so
    # the isinstance check matches the class the job module actually raised.
    live_browser = sys.modules["app.scraping.browser"]
    with pytest.raises(live_browser.BrowserUnavailableError) as excinfo:
        search_browser.discover_place_links(ScrapeJobSpec(workspace_id="0" * 32, keyword="x"))
    assert excinfo.value.cause == "playwright_not_installed"
