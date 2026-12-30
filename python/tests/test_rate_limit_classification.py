"""Deterministic tests for Google rate-limiting (HTTP 429/503/504) classification.

These use saved/mock bodies only: this sandbox has no egress to google.com, so no test here
claims to have reproduced a live throttle. What they pin down is the contract the operator
and the smoke test depend on — a throttled response is reported explicitly as
``rate_limited``/``blocked_by_google`` and never silently becomes ``unknown``, and the
extraction logic itself is untouched by the classification work.
"""

from pathlib import Path

import httpx
import pytest

from app.scraping.diagnostics import (
    RATE_LIMIT_STATUSES,
    classify_page,
    describe,
    is_rate_limit_status,
)
from app.scraping.errors import GoogleRateLimitedError

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "browser"
SORRY_429 = (FIXTURES / "http_429_sorry.html").read_text(encoding="utf-8")
BARE_429 = (FIXTURES / "http_429_bare.html").read_text(encoding="utf-8")


# --- the status predicate --------------------------------------------------------------


@pytest.mark.parametrize("code", RATE_LIMIT_STATUSES)
def test_throttle_statuses_are_recognised(code: int) -> None:
    assert is_rate_limit_status(code) is True


@pytest.mark.parametrize("code", [200, 302, 400, 403, 404, 500, None])
def test_other_statuses_are_not_throttles(code: int | None) -> None:
    assert is_rate_limit_status(code) is False


# --- classification: never `unknown` ---------------------------------------------------


def test_bare_429_body_is_rate_limited_not_unknown() -> None:
    """A 429 with no Google markup at all must still be diagnosed as throttling."""
    state = classify_page(
        "https://www.google.com/maps/search/coffeeshops+in+lisbon",
        "Too Many Requests",
        BARE_429,
        429,
    )
    assert state.kind == "rate_limited"
    assert state.status == 429
    assert "HTTP 429" in state.evidence
    assert state.needs_attention is True
    assert state.is_rate_limited is True


def test_429_status_outranks_markup() -> None:
    """HTTP status wins over page shape: rate limit beats app_shell / empty_page / unknown."""
    for html, title in (
        (SORRY_429, "Sorry..."),
        ("<html><head><title>Oops</title></head><body></body></html>", "Oops"),
        ("", ""),
        ("<!DOCTYPE html><html><body>whatever</body></html>", "Google Maps"),
    ):
        state = classify_page("https://www.google.com/maps/search/x", title, html, 429)
        assert state.kind == "rate_limited", f"{title!r} classified as {state.kind}"
        assert state.kind != "unknown"


@pytest.mark.parametrize("code", RATE_LIMIT_STATUSES)
def test_every_throttle_status_is_named(code: int) -> None:
    state = classify_page("https://www.google.com/maps/search/x", "", "<html></html>", code)
    assert state.kind == "rate_limited"
    assert state.status == code


def test_sorry_url_is_never_unknown_even_without_a_status() -> None:
    """Playwright can hand back a redirect to /sorry/ with no usable main-document status.

    Contract: it lands in the throttle family (``blocked`` here, Google's challenge page) and
    is flagged as rate limiting — never ``unknown``, which was the original complaint.
    """
    state = classify_page("https://www.google.com/sorry/index?continue=x", "Sorry...", "")
    assert state.kind in ("rate_limited", "blocked")
    assert state.kind != "unknown"
    assert state.is_rate_limited is True
    assert state.needs_attention is True


def test_captcha_markup_without_an_error_status_is_blocked() -> None:
    """Google sometimes serves the challenge page with status 200 — that is `blocked`."""
    state = classify_page(
        "https://www.google.com/maps/search/coffeeshops", "Access denied", SORRY_429, 200
    )
    assert state.kind == "blocked"
    assert state.is_rate_limited is True  # same family, different evidence


def test_non_throttle_error_status_is_http_error_not_unknown() -> None:
    state = classify_page("https://www.google.com/maps/search/x", "Error", "<html></html>", 500)
    assert state.kind == "http_error"
    assert state.status == 500


def test_success_status_does_not_invent_a_problem() -> None:
    """A 200 with real content keeps its classification: status is not a sledgehammer."""
    html = (FIXTURES / "search_results_feed.html").read_text(encoding="utf-8")
    state = classify_page("https://www.google.com/maps/search/cafe", "cafe", html, 200)
    assert state.kind == "results"
    assert state.is_rate_limited is False


# --- guidance: what the operator is told ----------------------------------------------


def test_rate_limit_advice_names_it_external_and_forbids_false_claims() -> None:
    state = classify_page(
        "https://www.google.com/maps/search/x", "Too Many Requests", BARE_429, 429
    )
    text = describe(state).lower()
    assert "429" in text
    assert "external" in text
    # The whole point of the ticket: a throttle must never be laundered into "working".
    assert "cannot be reported as working" in text
    # And we must not advise work this project refuses to do.
    for forbidden in ("proxy", "rotate", "bypass", "captcha solv"):
        assert forbidden not in text


def test_rate_limit_advice_does_not_blame_the_parser() -> None:  # noqa: E501
    """Same body: with a 429 it is throttling; without one it stays an unknown page."""
    throttled = classify_page(
        "https://www.google.com/maps/search/x", "Too Many Requests", BARE_429, 429
    )
    blind = classify_page("https://www.google.com/maps/search/x", "Too Many Requests", BARE_429)
    assert describe(throttled) != describe(blind)
    assert blind.kind in ("blocked", "unknown", "empty_page")
    assert "not a parsing or provisioning failure" in describe(throttled).lower()


# --- the typed error keeps httpx handlers working -------------------------------------


def _response(status_code: int) -> httpx.Response:
    request = httpx.Request("GET", "https://www.google.com/maps/search/coffeeshops+in+lisbon")
    return httpx.Response(status_code, request=request, text=BARE_429)


def test_rate_limit_error_is_an_http_status_error() -> None:
    """Subclassing keeps every existing ``except httpx.HTTPStatusError`` valid."""
    error = GoogleRateLimitedError(_response(429), keyword="coffee shops in Lisbon")
    assert isinstance(error, httpx.HTTPStatusError)
    assert error.cause == "rate_limited"
    assert "429" in str(error)
    assert "coffee shops in Lisbon" in str(error)
    with pytest.raises(httpx.HTTPStatusError):
        raise error
