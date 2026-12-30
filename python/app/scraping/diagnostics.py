"""Page-state diagnostics for browser-mode scraping (no Playwright import required).

Browser Mode previously returned an empty list for *every* non-success condition, so an
operator could not tell "Google changed its layout" apart from "we were served a consent
interstitial" or "we hit a CAPTCHA". These helpers classify what was actually rendered,
from data that is captured offline and unit-tested against fixtures: the final URL, the
document title, and the page HTML.

Deliberately heuristic and ordered: consent and CAPTCHA are checked BEFORE concluding that
selectors are stale, because those two states legitimately contain no results markup at all
and would otherwise be misdiagnosed as a layout change.
"""

import re
from dataclasses import dataclass

CONSENT_HOSTS = ("consent.google.com", "consent.youtube.com")
BLOCKED_HOSTS = ("g.co/recaptcha", "www.google.com/sorry", "google.com/sorry")

# Text that only appears on Google's consent interstitial.
_CONSENT_MARKERS = (
    "consent.google.com",
    'form action="https://consent.google.com',
    "before you continue to google",
    "do you agree to these",
    "accept all",
    "alle akzeptieren",
    "tout accepter",
    "reject all",
    "ablehnen",
)

# Text/attributes that only appear on a CAPTCHA or automated-access block.
_CAPTCHA_MARKERS = (
    "id=\"captcha-form\"",
    "recaptcha",
    "unusual traffic from your computer network",
    "not a robot",
    "enable js and cookies",
    "/sorry/",
    "captcha-i",
)

# Result markup that must exist for a search page to be usable at all.
_FEED_MARKERS = ("role=\"feed\"", "div[role=feed]")


@dataclass(frozen=True)
class PageState:
    """What the browser was actually served."""

    kind: str  # consent | blocked | app_shell | results | empty_page | unknown
    evidence: tuple[str, ...] = ()
    url: str = ""
    title: str = ""

    @property
    def needs_attention(self) -> bool:
        return self.kind in ("consent", "blocked", "empty_page")


def _lower(haystack: str) -> str:
    return (haystack or "").lower()


def _hits(text: str, markers: tuple[str, ...]) -> list[str]:
    lowered = _lower(text)
    return [marker for marker in markers if marker in lowered]


def detect_consent(url: str = "", html: str = "") -> bool:
    """True when Google served a consent/cookie interstitial instead of content."""
    if any(host in _lower(url) for host in CONSENT_HOSTS):
        return True
    return len(_hits(html, _CONSENT_MARKERS)) >= 2


def detect_captcha(url: str = "", html: str = "") -> bool:
    """True when the request was rate-limited / challenged rather than answered."""
    lowered_url = _lower(url)
    if any(host.lower() in lowered_url for host in BLOCKED_HOSTS):
        return True
    return bool(_hits(html, _CAPTCHA_MARKERS))


def classify_page(url: str = "", title: str = "", html: str = "") -> PageState:
    """Order matters: a block page contains no result markup by design."""
    if detect_captcha(url=url, html=html):
        evidence = _hits(html, _CAPTCHA_MARKERS) or ["url"]
        return PageState("blocked", tuple(evidence), url, title)

    if detect_consent(url=url, html=html):
        evidence = _hits(html, _CONSENT_MARKERS) or ["consent host in url"]
        return PageState("consent", tuple(evidence), url, title)

    stripped = (html or "").strip()
    if len(stripped) < 200:
        return PageState("empty_page", (f"html length {len(stripped)}",), url, title)

    if any(marker in stripped for marker in _FEED_MARKERS):
        return PageState("results", ("feed element present",), url, title)

    if "APP_INITIALIZATION_STATE" in stripped:
        # Real Maps app shell, but no rendered feed: either the SPA had not finished
        # painting (timing) or Google changed the result markup (layout drift).
        return PageState(
            "app_shell", ("APP_INITIALIZATION_STATE present, no role=feed",), url, title
        )

    return PageState("unknown", ("no feed markup and no app state",), url, title)


_PLACE_HREF = re.compile(r"/maps/place/[^\"'\s]+")
_JSON_ERRORS = (re.compile(r"json\.parse", re.I),)


def summarize_html(html: str) -> dict[str, int]:
    """Counts an operator can compare against expectations without reading the HTML."""
    lowered = _lower(html)
    return {
        "bytes": len(html or ""),
        "place_links": len(_PLACE_HREF.findall(lowered)),
        "feed_elements": lowered.count('role="feed"') + lowered.count("role='feed'"),
        "jsaction_blocks": lowered.count("jsaction="),
        "has_app_init_state": int("APP_INITIALIZATION_STATE" in (html or "")),
        "buttons": lowered.count("<button"),
    }


def describe(state: PageState) -> str:
    """One-line operator-facing explanation with the fix hint."""
    if state.kind == "consent":
        return (
            "consent interstitial served instead of results — Google redirected to "
            f"{state.url.split('?')[0]}; needs a CONSENT_COOKIE (SOCS/CONSENT) or the "
            "consent form clicked"
        )
    if state.kind == "blocked":
        return (
            "Google blocked the request (CAPTCHA / unusual traffic) — reduce concurrency, "
            "rotate egress IP or proxy, and back off"
        )
    if state.kind == "app_shell":
        return (
            "Maps app shell loaded but no role=feed results — either the SPA was scraped "
            "before it painted (wait/scroll timing) or the result markup changed"
        )
    if state.kind == "empty_page":
        return "page had no usable content — navigation failed or was intercepted"
    if state.kind == "results":
        return "results markup present"
    return "unrecognised page state"
