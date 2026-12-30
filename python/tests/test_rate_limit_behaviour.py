"""Behaviour under a throttled Google: typed errors, smoke-test verdicts, exit code.

All responses are mocked/saved — this sandbox has no egress to google.com. The point of
these tests is the *reporting* contract: 429 must surface as an external, named condition,
must never be reported as a passing extraction, and must never be treated as a parser bug.
"""

import importlib.util
import sys
from pathlib import Path

import httpx
import pytest

from app.scraping.browser import BrowserUnavailableError
from app.scraping.diagnostics import classify_page
from app.scraping.errors import GoogleRateLimitedError
from app.scraping.jobs.place_browser import BrowserPageUnavailableError, _classify
from app.scraping.jobs.search_fast import run_fast_search
from app.scraping.schemas import ScrapeJobSpec

SMOKE_PATH = Path(__file__).resolve().parents[1] / "scripts" / "scrape_mode_smoke.py"
BARE_429 = (
    Path(__file__).resolve().parent / "fixtures" / "browser" / "http_429_bare.html"
).read_text(encoding="utf-8")


def _module(key: str) -> object:
    """Return the module the production code will actually import.

    ``import a.b.c as m`` binds ``a.b.c`` via an attribute lookup on the parent package,
    which can be a stale object when another test has evicted ``sys.modules``; ``from a.b.c
    import name`` resolves ``sys.modules["a.b.c"]``. Patching the latter is what takes effect.
    """
    return importlib.import_module(key)


def _load_smoke() -> object:
    spec = importlib.util.spec_from_file_location("scrape_mode_smoke", SMOKE_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _job_spec(**kwargs: object) -> ScrapeJobSpec:
    base = {
        "workspace_id": "0" * 32,
        "keyword": "coffee shops in Lisbon",
        "fast_mode": True,
        "max_depth": 1,
        "timeout_seconds": 30,
    }
    base.update(kwargs)
    return ScrapeJobSpec(**base)  # type: ignore[arg-type]


# --- Fast Mode -----------------------------------------------------------------------


def _client_with(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)


def test_fast_mode_raises_a_typed_error_on_429() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, text=BARE_429)

    client = _client_with(handler)
    with pytest.raises(GoogleRateLimitedError) as caught:
        run_fast_search(_job_spec(), client=client)
    error = caught.value
    assert error.response.status_code == 429
    assert error.cause == "rate_limited"
    # Never silently "succeeded with zero results".
    assert "0" not in str(error).lower().split("http")[0]


def test_fast_mode_rate_limit_error_still_catches_as_http_status_error() -> None:
    """Backward compatibility: existing generic handlers keep working."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text=BARE_429)

    with pytest.raises(httpx.HTTPStatusError):
        run_fast_search(_job_spec(), client=_client_with(handler))


def test_fast_mode_does_not_mistake_500_for_a_throttle() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="server error")

    with pytest.raises(httpx.HTTPStatusError) as caught:
        run_fast_search(_job_spec(), client=_client_with(handler))
    assert not isinstance(caught.value, GoogleRateLimitedError)


def test_fast_mode_extraction_is_unchanged_on_success() -> None:
    """A 200 still parses exactly as before: the 429 work is classification only."""
    import json

    # Same payload shape tests/test_parsers.py proves the parser against.
    business = [None] * 80
    business[0] = "input-1"
    business[2] = ["123 Main St", "Lisbon"]
    business[4] = [None] * 9
    business[4][7] = 4.6
    business[4][8] = 142
    business[7] = ["https://cafe.example"]
    business[9] = [None, None, 38.72, -9.14]
    business[10] = "0x1:0x2"
    business[11] = "Brew House"
    business[13] = ["Cafe", "Bakery"]
    business[78] = "ChIJabc"
    item = [None] * 15
    item[14] = business
    blob = ")]}'\n" + json.dumps([[None, [None, item]]])

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=blob)

    entries = run_fast_search(_job_spec(), client=_client_with(handler))
    assert [e.title for e in entries] == ["Brew House"]
    assert [e.place_id for e in entries] == ["ChIJabc"]


# --- Browser Mode: place page --------------------------------------------------------


class FakePage:
    """Minimal stand-in for a Playwright Page."""

    def __init__(self, url: str, title: str, html: str) -> None:
        self.url = url
        self._title = title
        self._html = html

    def title(self) -> str:
        return self._title

    def content(self) -> str:
        return self._html


def test_place_page_429_raises_not_unknown() -> None:
    page = FakePage("https://www.google.com/maps/search/x", "Too Many Requests", BARE_429)
    with pytest.raises(BrowserPageUnavailableError) as caught:
        _classify(page, 429)
    assert caught.value.kind == "rate_limited"
    assert "429" in str(caught.value)


def test_place_page_other_error_status_is_named() -> None:
    page = FakePage("https://www.google.com/maps/search/x", "", "<html></html>")
    with pytest.raises(BrowserPageUnavailableError) as caught:
        _classify(page, 500)
    assert caught.value.kind == "http_error"


def test_place_page_without_status_still_classifies_as_before() -> None:
    """No status available (redirect, aborted nav): old heuristics still apply."""
    page = FakePage("https://www.google.com/sorry/index", "Sorry...", BARE_429)
    with pytest.raises(BrowserPageUnavailableError):
        _classify(page)


# --- smoke test reporting ------------------------------------------------------------


def test_smoke_fast_mode_reports_rate_limited_not_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    smoke = _load_smoke()

    def boom(*a: object, **k: object) -> list:
        request = httpx.Request("GET", "https://maps.google.com/search")
        response = httpx.Response(429, request=request, text=BARE_429)
        raise GoogleRateLimitedError(response, keyword="dentist mumbai")

    fast_module = _module("app.scraping.jobs.search_fast")
    monkeypatch.setattr(fast_module, "run_fast_search", boom)
    status, detail = smoke.check_fast_mode("dentist mumbai", egress=True)
    assert status == smoke.RATE_LIMITED
    assert status != smoke.OK
    assert status != smoke.FAIL
    assert "429" in detail


def test_smoke_browser_mode_reports_rate_limited_when_blocked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    smoke = _load_smoke()

    def boom(*a: object, **k: object) -> None:
        raise BrowserUnavailableError(
            "Google rate-limited the search request", cause="blocked_by_google", hint=""
        )

    browser_module = _module("app.scraping.jobs.search_browser")
    monkeypatch.setattr(browser_module, "discover_place_links_detailed", boom)
    status, detail = smoke.check_browser_mode("dentist mumbai", egress=True)
    assert status == smoke.RATE_LIMITED, detail
    assert status != smoke.OK, "a 429 must never be reported as a passing extraction"
    assert "rate" in detail.lower() or "refused" in detail.lower()


def test_smoke_place_page_reports_rate_limited_from_page_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    smoke = _load_smoke()

    def boom(*a: object, **k: object) -> None:
        raise BrowserPageUnavailableError(
            "Google answered HTTP 429 instead of a place", kind="rate_limited", url="https://x"
        )

    place_module = _module("app.scraping.jobs.place_browser")
    monkeypatch.setattr(place_module, "extract_place_from_page", boom)
    status, _detail = smoke.check_place_extraction(egress=True)
    assert status == smoke.RATE_LIMITED


def test_smoke_exit_is_tempfail_when_only_rate_limited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """429 alone => exit 75 (EX_TEMPFAIL): inconclusive, not a green run and not a regression."""
    smoke = _load_smoke()
    monkeypatch.setattr(smoke, "probe_egress", lambda: True)
    monkeypatch.setattr(
        smoke, "check_fast_mode", lambda keyword, egress: (smoke.RATE_LIMITED, "HTTP 429")
    )
    monkeypatch.setattr(
        smoke,
        "check_browser_mode",
        lambda keyword, egress: (smoke.RATE_LIMITED, "blocked_by_google"),
    )
    monkeypatch.setattr(
        smoke, "check_place_extraction", lambda egress: (smoke.RATE_LIMITED, "rate_limited")
    )
    monkeypatch.setattr(sys, "argv", ["scrape_mode_smoke.py"])
    assert smoke.main() == smoke.EXIT_RATE_LIMITED == 75  # EX_TEMPFAIL


def test_smoke_exit_is_fail_on_a_real_code_fault(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A genuine regression must not be hidden behind a 429."""
    smoke = _load_smoke()
    monkeypatch.setattr(smoke, "probe_egress", lambda: True)
    monkeypatch.setattr(
        smoke, "check_fast_mode", lambda keyword, egress: (smoke.RATE_LIMITED, "HTTP 429")
    )
    monkeypatch.setattr(
        smoke, "check_browser_mode", lambda keyword, egress: (smoke.FAIL, "AttributeError")
    )
    monkeypatch.setattr(
        smoke, "check_place_extraction", lambda egress: (smoke.OK, "extracted")
    )
    monkeypatch.setattr(sys, "argv", ["scrape_mode_smoke.py"])
    assert smoke.main() == smoke.EXIT_FAIL == 1


def test_smoke_exit_code_is_ok_when_all_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    smoke = _load_smoke()
    monkeypatch.setattr(smoke, "probe_egress", lambda: True)
    monkeypatch.setattr(smoke, "check_fast_mode", lambda keyword, egress: (smoke.OK, "12 entries"))
    monkeypatch.setattr(
        smoke, "check_browser_mode", lambda keyword, egress: (smoke.OK, "20 links")
    )
    monkeypatch.setattr(smoke, "check_place_extraction", lambda egress: (smoke.OK, "extracted"))
    monkeypatch.setattr(sys, "argv", ["scrape_mode_smoke.py"])
    assert smoke.main() == smoke.EXIT_OK == 0


# --- no prohibited machinery is introduced -------------------------------------------


def test_no_proxy_or_captcha_bypass_was_introduced() -> None:
    """Requirement: report 429 honestly, do not build evasion tooling."""
    from app.scraping import diagnostics, errors
    from app.scraping.jobs import place_browser, search_browser, search_fast

    # Scan for *usage*, not prose: these modules explain in comments that we refuse this.
    forbidden = ("proxies=", "proxy=", "http_proxy", "socks5", "solve_captcha",
                 "2captcha", "anticaptcha", "captcha_solver")
    smoke_source = SMOKE_PATH.read_text(encoding="utf-8").lower()
    for source in (
        Path(diagnostics.__file__), Path(errors.__file__), Path(search_fast.__file__),
        Path(search_browser.__file__), Path(place_browser.__file__), SMOKE_PATH,
    ):
        text = source.read_text(encoding="utf-8").lower()
        for token in forbidden:
            assert token not in text, f"{source.name} uses {token!r}"
    assert "proxies=" not in smoke_source

    # And no retry loops were added around the scrape calls.
    for name in ("search_fast.py", "search_browser.py", "place_browser.py"):
        source = (
            Path(__file__).resolve().parents[1] / "app" / "scraping" / "jobs" / name
        ).read_text(encoding="utf-8")
        assert "max_retries" not in source
        assert "tenacity" not in source
        assert "while True" not in source


def test_rate_limit_detection_is_pure_classification() -> None:
    """classify_page has no side effects: same input, same verdict."""
    a = classify_page("https://www.google.com/maps/search/x", "Too Many Requests", BARE_429, 429)
    b = classify_page("https://www.google.com/maps/search/x", "Too Many Requests", BARE_429, 429)
    assert a == b
    assert a.kind == "rate_limited"


# --- Browser Mode search, driven through a fake Playwright page ------------------------


class FakeResponse:
    def __init__(self, status: int) -> None:
        self.status = status


class FakeElementHandle:
    def __init__(self, href: str | None = None) -> None:
        self._href = href

    def get_attribute(self, name: str) -> str | None:
        return self._href if name == "href" else None

    def evaluate(self, script: str) -> None:  # noqa: ARG002 - scroll stub
        return None


class FakeLocator:
    def __init__(self, handles: list[FakeElementHandle]) -> None:
        self._handles = handles

    def count(self) -> int:
        return len(self._handles)

    def nth(self, idx: int) -> FakeElementHandle:
        return self._handles[idx]

    def evaluate(self, script: str) -> None:  # noqa: ARG002 - scroll stub
        return None


class FakeSearchPage:
    """Stands in for a Playwright Page: one scripted status, one scripted DOM."""

    def __init__(self, status: int, hrefs: list[str]) -> None:
        self.url = "https://www.google.com/maps/search/coffee+shops"
        self._status = status
        self._hrefs = hrefs

    def goto(self, url: str, **kwargs: object) -> FakeResponse:  # noqa: ARG002
        return FakeResponse(self._status)

    def title(self) -> str:
        return "coffee shops - Google Maps" if self._status == 200 else "Too Many Requests"

    def content(self) -> str:
        if self._status != 200:
            return BARE_429
        anchors = "".join(
            f'<div jsaction="c:o"><a href="{h}" class="HfZSgf">Brew Cafe</a></div>'
            for h in self._hrefs
        )
        return (
            "<html><head><title>coffee shops - Google Maps</title>"
            '<script>window.APP_INITIALIZATION_STATE=[[0,0,0],[1,2]];</script>'
            f"</head><body><main><div role=\"feed\" aria-label=\"Results\">{anchors}</div>"
            "<div>Some further rendered chrome so the page is not treated as empty.</div>"
            "</main></body></html>"
        )

    def wait_for_selector(self, selector: str, **kwargs: object) -> None:  # noqa: ARG002
        if self._status != 200:
            raise TimeoutError("feed never attached")

    def wait_for_load_state(self, state: str, **kwargs: object) -> None:  # noqa: ARG002
        return None

    def wait_for_timeout(self, ms: int) -> None:  # noqa: ARG002
        return None

    def evaluate(self, script: str) -> bool:  # noqa: ARG002
        return False

    def locator(self, selector: str) -> FakeLocator:
        if selector == "div[role=feed]":
            return FakeLocator([] if self._status != 200 else [FakeElementHandle()])
        return FakeLocator(
            [FakeElementHandle(h) for h in self._hrefs] if self._status == 200 else []
        )


class _FakeBrowser:
    def __init__(self, page: FakeSearchPage) -> None:
        self._page = page

    def new_context(self, **kwargs: object) -> "_FakeBrowser":
        return self

    def new_page(self) -> FakeSearchPage:
        return self._page

    def close(self) -> None:
        return None


@pytest.fixture
def fake_playwright(monkeypatch: pytest.MonkeyPatch):  # noqa: ANN201
    """Replace Chromium launch with a scripted page (no browser binary in this sandbox)."""
    from app.scraping.jobs import search_browser

    def _install(page: FakeSearchPage) -> None:
        monkeypatch.setattr(
            search_browser, "launch_chromium", lambda chromium, **kw: _FakeBrowser(page)
        )
        monkeypatch.setattr(search_browser, "new_browser_context", lambda browser, **kw: browser)

    return _install


def _browser_spec() -> ScrapeJobSpec:
    return _job_spec(fast_mode=False, max_depth=2)


def test_browser_search_429_raises_and_never_reports_success(fake_playwright) -> None:
    from app.scraping.jobs.search_browser import discover_place_links_detailed

    fake_playwright(FakeSearchPage(429, []))
    with pytest.raises(BrowserUnavailableError) as caught:
        discover_place_links_detailed(_browser_spec())
    assert caught.value.cause == "blocked_by_google"
    assert "rate-limited" in str(caught.value)


@pytest.mark.parametrize("status", [429, 503, 504])
def test_browser_search_names_every_throttle_status(fake_playwright, status: int) -> None:
    from app.scraping.jobs.search_browser import discover_place_links_detailed

    fake_playwright(FakeSearchPage(status, []))
    with pytest.raises(BrowserUnavailableError) as caught:
        discover_place_links_detailed(_browser_spec())
    assert caught.value.cause == "blocked_by_google"
    assert "rate-limited" in str(caught.value)


def test_browser_search_still_extracts_links_on_200(fake_playwright) -> None:
    """Extraction logic is preserved: a good page yields links exactly as before."""
    from app.scraping.jobs.search_browser import discover_place_links_detailed

    hrefs = ["/maps/place/Brew+Cafe/-/data", "/maps/place/Rua+Bica/-/data"]
    fake_playwright(FakeSearchPage(200, hrefs))
    outcome = discover_place_links_detailed(_browser_spec())
    assert outcome.links == hrefs
    assert outcome.http_status == 200
    assert outcome.state is not None and outcome.state.kind == "results"


def test_browser_search_records_the_http_status_for_diagnostics(fake_playwright) -> None:
    from app.scraping.jobs.search_browser import discover_place_links_detailed

    fake_playwright(FakeSearchPage(200, ["/maps/place/X/-/data"]))
    outcome = discover_place_links_detailed(_browser_spec())
    assert outcome.http_status == 200
    assert outcome.explanation
