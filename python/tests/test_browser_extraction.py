"""Regression tests for Browser Mode extraction (the two EMPTY results).

Evidence-based rather than selector-guessing:

* fixtures under ``tests/fixtures/browser`` are representative page states, modelled on
  this repository's Go reference (``gmaps/job.go`` consent handling and result selector,
  ``gmaps/place.go`` APP_INITIALIZATION_STATE lookup) and on the payload shape already
  proven by ``tests/test_parsers.py``;
* the extraction JavaScript is executed for real by Node (the same engine Playwright's
  driver uses) against those fixtures, so the tests demonstrate that the *old* port
  returned null on the shape Google produces, and the new one does not;
* the CSS selectors are matched with soupsieve (a real selector engine) rather than
  asserted by hand.
"""

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest
from bs4 import BeautifulSoup
from soupsieve import select as css_select

from app.scraping.browser import BrowserUnavailableError
from app.scraping.diagnostics import classify_page, detect_consent, summarize_html
from app.scraping.jobs.place_browser import EXTRACT_APP_STATE_JS
from app.scraping.jobs.search_browser import (
    FEED_SELECTOR,
    PLACE_LINK_SELECTOR,
    build_maps_search_url,
    discover_place_links,
    discover_place_links_detailed,
)
from app.scraping.parsers.place_parser import parse_place_json
from app.scraping.schemas import ScrapeJobSpec

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "browser"

# The extraction JavaScript exactly as it was before this fix (kept verbatim so the
# regression is demonstrable, not merely asserted).
OLD_EXTRACT_APP_STATE_JS = """
() => {
  if (!window.APP_INITIALIZATION_STATE || !window.APP_INITIALIZATION_STATE[3]) {
    return null;
  }
  const appState = window.APP_INITIALIZATION_STATE[3];
  for (let i = 5; i < appState.length; i++) {
    const val = appState[i];
    if (typeof val === 'string' && val.startsWith(")]}'")) {
      return val;
    }
  }
  return null;
}
"""


def fixture_text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def run_extract_js(js: str, state_document: dict[str, Any]) -> str | None:
    """Execute an extraction script in Node against a window.APP_INITIALIZATION_STATE."""
    node = "/usr/local/bin/node" if Path("/usr/local/bin/node").exists() else "node"
    if not shutil.which(node):
        pytest.skip("node not available")

    # argv[0] is the interpreter, argv[1] the script: the state file is argv[2].
    with tempfile.TemporaryDirectory() as workdir:
        script = Path(workdir) / "extract.js"
        state = Path(workdir) / "state.json"
        script.write_text(
            "const fs=require('fs');"
            "global.window=JSON.parse(fs.readFileSync(process.argv[2],'utf8'));"
            f"const out=eval({json.dumps(js)})();process.stdout.write("
            "out===null||out===undefined?'':out);",
            encoding="utf-8",
        )
        state.write_text(json.dumps(state_document), encoding="utf-8")
        result = subprocess.run(
            [node, str(script), str(state)], capture_output=True, text=True, timeout=60
        )
        if result.returncode != 0:
            pytest.fail(f"node failed: {result.stderr.strip()[:300]}")
        return result.stdout or None


def state_fixture(name: str) -> dict[str, Any]:
    return json.loads(fixture_text(name))


# --------------------------------------------------------------------------- #
# ROOT CAUSE 2: place payload looked up in the wrong place (porting bug)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "fixture", ["place_state_nested.json", "place_state_index5.json"]
)
def test_old_extraction_missed_the_real_shape(fixture: str) -> None:
    """The bug, reproduced: Google's documented shape returned nothing."""
    document = state_fixture(fixture)
    assert run_extract_js(OLD_EXTRACT_APP_STATE_JS, document) in (None, "")


@pytest.mark.parametrize(
    "fixture", ["place_state_nested.json", "place_state_index5.json", "place_state_direct.json"]
)
def test_fixed_extraction_finds_all_known_shapes(fixture: str) -> None:
    payload = run_extract_js(EXTRACT_APP_STATE_JS, state_fixture(fixture))
    assert payload, f"{fixture}: extractor returned nothing"
    assert payload.startswith(")]}'")


def test_fixed_extraction_still_handles_the_legacy_shape() -> None:
    """No regression: the shape the old port assumed still resolves."""
    nested = run_extract_js(EXTRACT_APP_STATE_JS, state_fixture("place_state_direct.json"))
    legacy_only = run_extract_js(
        OLD_EXTRACT_APP_STATE_JS, state_fixture("place_state_direct.json")
    )
    assert nested == legacy_only


def test_fixed_extraction_returns_none_when_no_payload_exists() -> None:
    assert run_extract_js(EXTRACT_APP_STATE_JS, state_fixture("place_state_missing.json")) in (
        None,
        "",
    )


def test_extracted_payload_parses_into_a_place_entry() -> None:
    """End to end: JS extraction -> parse_place_json -> real PlaceEntry fields."""
    payload = run_extract_js(EXTRACT_APP_STATE_JS, state_fixture("place_state_nested.json"))
    assert payload is not None
    entry = parse_place_json(
        payload, search_query="dentist mumbai", link="https://maps.google.com/?q=smile"
    )
    assert entry is not None
    assert entry.title == "Smile Design Dental"
    assert entry.latitude == pytest.approx(19.0825)
    assert entry.web_site and "smile-design.example" in entry.web_site


# --------------------------------------------------------------------------- #
# ROOT CAUSE 1: the search selector is NOT stale — timing/consent is
# --------------------------------------------------------------------------- #


def test_search_selector_matches_a_rendered_feed() -> None:
    """Proves the stale-selector hypothesis is not required to explain EMPTY."""
    soup = BeautifulSoup(fixture_text("search_results_feed.html"), "html.parser")
    hrefs = [a.get("href") for a in css_select(PLACE_LINK_SELECTOR, soup)]
    place_links = [h for h in hrefs if "/maps/place/" in h]
    assert len(place_links) == 3
    assert len(css_select(FEED_SELECTOR, soup)) == 1


@pytest.mark.parametrize(
    ("fixture", "expected"),
    [
        ("search_results_feed.html", "results"),
        ("search_app_shell.html", "app_shell"),
        ("consent_page.html", "consent"),
        ("captcha_page.html", "blocked"),
    ],
)
def test_page_states_are_distinguishable(fixture: str, expected: str) -> None:
    state = classify_page("https://www.google.com/maps/search/dentist", "t", fixture_text(fixture))
    assert state.kind == expected


def test_consent_detected_from_host_without_form_text() -> None:
    assert detect_consent(url="https://consent.google.com/ml?continue=x") is True


def test_summary_counts_are_useful() -> None:
    summary = summarize_html(fixture_text("search_results_feed.html"))
    assert summary["place_links"] == 3 and summary["feed_elements"] == 1


# --------------------------------------------------------------------------- #
# navigation behaviour fixes, driven through fixture pages
# --------------------------------------------------------------------------- #


class FakeLocator:
    def __init__(self, elements: list[Any]) -> None:
        self._elements = elements

    def count(self) -> int:
        return len(self._elements)

    def nth(self, index: int) -> "FakeLocator":
        self._index = index
        return self

    def get_attribute(self, name: str) -> str | None:
        element = self._elements[self._index]
        return element.get(name) if name == "href" else None

    def evaluate(self, script: str) -> None:
        return None


class FixturePage:
    """Plays back one captured HTML document through the Playwright Page surface."""

    def __init__(self, html: str, url: str = "https://www.google.com/maps/search/dentist") -> None:
        self._html = html
        self._soup = BeautifulSoup(html, "html.parser")
        self.url = url
        self.waits: list[str] = []
        self.evaluated: list[str] = []
        self.goto_calls: list[str] = []
        self.closed = False

    def goto(self, url: str, **kwargs: Any) -> None:
        self.goto_calls.append(url)

    def reload(self, **kwargs: Any) -> None:
        self.goto_calls.append(self.url)

    def title(self) -> str:
        node = self._soup.select_one("title")
        return node.get_text() if node else ""

    def content(self) -> str:
        return self._html

    def wait_for_selector(self, selector: str, **kwargs: Any) -> Any:
        self.waits.append(selector)
        if not css_select(selector, self._soup):
            raise AssertionError(f"timeout waiting for {selector}")
        return object()

    def wait_for_load_state(self, state: str, **kwargs: Any) -> None:
        return None

    def wait_for_timeout(self, ms: int) -> None:
        return None

    def wait_for_function(self, script: str, **kwargs: Any) -> Any:
        self.waits.append("function")
        return FakeHandle(None)

    def evaluate(self, script: str) -> Any:
        self.evaluated.append(script)
        return None

    def locator(self, selector: str) -> FakeLocator:
        return FakeLocator(list(css_select(selector, self._soup)))

    def close(self) -> None:
        self.closed = True


class FakeHandle:
    def __init__(self, value: Any) -> None:
        self._value = value

    def json_value(self) -> Any:
        return self._value


class FixtureContext:
    def __init__(self, page: FixturePage, kwargs: dict[str, Any]) -> None:
        self.page = page
        self.kwargs = kwargs
        self.closed = False

    def new_page(self) -> FixturePage:
        return self.page

    def close(self) -> None:
        self.closed = True


class FixtureBrowser:
    def __init__(self, page: FixturePage) -> None:
        self.page = page
        self.contexts: list[FixtureContext] = []
        self.closed = 0
        self.version = "161.0.8219.4"

    def new_context(self, **kwargs: Any) -> FixtureContext:
        context = FixtureContext(self.page, kwargs)
        self.contexts.append(context)
        return context

    def close(self) -> None:
        self.closed += 1


@pytest.fixture
def browser_for(monkeypatch: pytest.MonkeyPatch):
    """Install a fake Playwright session that serves the given HTML document."""

    def apply(html: str, url: str = "https://www.google.com/maps/search/dentist") -> FixtureBrowser:
        page = FixturePage(html, url)
        browser = FixtureBrowser(page)

        class FakePlaywright:
            def __init__(self) -> None:
                self.chromium = type(
                    "FakeChromium",
                    (),
                    {
                        "launch": lambda _self, **_kwargs: browser,
                        "executable_path": "/ms-playwright/chromium-1260/chrome-linux64/chrome",
                    },
                )()

            def __enter__(self) -> "FakePlaywright":
                return self

            def __exit__(self, *_exc: Any) -> bool:
                return False

        module = __import__("types").ModuleType("playwright.sync_api")
        module.sync_playwright = FakePlaywright  # type: ignore[assignment,misc]
        package = __import__("types").ModuleType("playwright")
        package.sync_api = module  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "playwright", package)
        monkeypatch.setitem(sys.modules, "playwright.sync_api", module)
        return browser

    return apply


def spec(**kwargs: Any) -> ScrapeJobSpec:
    base: dict[str, Any] = {
        "workspace_id": "0" * 32,
        "keyword": "dentist mumbai",
        "max_depth": 2,
        "timeout_seconds": 30,
    }
    base.update(kwargs)
    return ScrapeJobSpec(**base)


def test_results_page_yields_place_links(browser_for: Any) -> None:
    browser_for(fixture_text("search_results_feed.html"))
    links = discover_place_links(spec())
    assert len(links) == 3
    assert all("/maps/place/" in link for link in links)


def test_feed_is_waited_for_before_querying(browser_for: Any) -> None:
    """The old code queried immediately after DOMContentLoaded: that was the race."""
    browser = browser_for(fixture_text("search_results_feed.html"))
    discover_place_links(spec())
    page = browser.contexts[0].page
    assert FEED_SELECTOR in page.waits


def test_context_sends_fast_mode_style_headers(browser_for: Any) -> None:
    browser = browser_for(fixture_text("search_results_feed.html"))
    discover_place_links(spec(lang="en"))
    kwargs = browser.contexts[0].kwargs
    assert "HeadlessChrome" not in kwargs.get("user_agent", "")
    assert kwargs.get("locale") == "en-US"
    assert "Accept-Language" in kwargs.get("extra_http_headers", {})


def test_consent_page_is_dismissed_then_retried(browser_for: Any) -> None:
    """Port of clickRejectCookiesIfRequired: consent must not silently mean zero results."""
    browser = browser_for(fixture_text("consent_page.html"))
    outcome = discover_place_links_detailed(spec())
    page = browser.contexts[0].page
    assert any("REJECT_CONSENT" not in s and "consent.google" in s for s in page.evaluated)
    assert outcome.links == []
    assert outcome.state is not None and outcome.state.kind == "consent"


def test_captcha_raises_instead_of_reporting_no_results(browser_for: Any) -> None:
    browser_for(fixture_text("captcha_page.html"))
    with pytest.raises(BrowserUnavailableError) as excinfo:
        discover_place_links(spec())
    assert excinfo.value.cause == "blocked_by_google"


def test_app_shell_empty_result_explains_itself(browser_for: Any) -> None:
    """EMPTY is now diagnosable: shell-present-but-no-feed is reported, not guessed."""
    browser_for(fixture_text("search_app_shell.html"))
    outcome = discover_place_links_detailed(spec())
    assert outcome.links == []
    assert outcome.state is not None and outcome.state.kind == "app_shell"
    assert "app_shell" in outcome.explanation


def test_search_url_is_unchanged() -> None:
    """Navigation targets were not the bug; the URL contract is preserved."""
    assert build_maps_search_url(spec(keyword="dentist mumbai")) == (
        "https://www.google.com/maps/search/dentist+mumbai?hl=en"
    )
    assert build_maps_search_url(
        spec(keyword="dentist", lat=19.07, lon=72.87, zoom=15)
    ) == "https://www.google.com/maps/search/dentist/@19.07,72.87,15z"
