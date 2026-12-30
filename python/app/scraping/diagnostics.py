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


# Google answers with these when it is throttling us rather than when anything about our
# parsing is wrong. 429 is the observed live case; 503 is its sibling under load.
RATE_LIMIT_STATUSES = (429, 503, 504)

# Kinds that mean "Google did not answer with content", i.e. external conditions an
# operator must act on. Never to be reported as a passing extraction.
ATTENTION_KINDS = frozenset({"consent", "blocked", "rate_limited", "empty_page"})


@dataclass(frozen=True)
class PageState:
    """What the browser was actually served."""

    kind: str  # rate_limited | consent | blocked | app_shell | results | empty_page | unknown
    evidence: tuple[str, ...] = ()
    url: str = ""
    title: str = ""
    status: int | None = None

    @property
    def needs_attention(self) -> bool:
        return self.kind in ATTENTION_KINDS

    @property
    def is_rate_limited(self) -> bool:
        """Whether Google throttled or challenged us, whichever evidence proved it.

        ``blocked`` counts: Google's CAPTCHA/``Sorry`` page *is* its automated-query
        response, and it can arrive with HTTP 200. Callers that must distinguish the
        transport answer from the challenge page read ``kind`` / ``status`` directly.
        """
        return self.kind in ("rate_limited", "blocked") or self.status in RATE_LIMIT_STATUSES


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


def is_rate_limit_status(status: int | None) -> bool:
    return status is not None and int(status) in RATE_LIMIT_STATUSES


def classify_page(
    url: str = "", title: str = "", html: str = "", status: int | None = None
) -> PageState:
    """Order matters, and the transport answer outranks the markup heuristics.

    1. an HTTP 429/503/504 *is* rate limiting even when the body looks like anything else;
    2. then CAPTCHA/``Sorry`` block markup, then the consent interstitial — both of those
       legitimately contain no results markup and would otherwise be misread as layout
       drift, which is exactly what made the previous diagnosis ambiguous;
    3. only then the content-page heuristics.
    """
    if status is not None and int(status) in RATE_LIMIT_STATUSES:
        code = int(status)
        evidence = [f"HTTP {code}"]
        if "sorry" in _lower(url):
            evidence.append("/sorry/ in url")
        if _hits(title, ("sorry",)):
            evidence.append(f"title {title!r}")
        return PageState("rate_limited", tuple(evidence), url, title, code)

    if detect_captcha(url=url, html=html):
        evidence = _hits(html, _CAPTCHA_MARKERS) or ["url"]
        return PageState("blocked", tuple(evidence), url, title, status)

    if detect_consent(url=url, html=html):
        evidence = _hits(html, _CONSENT_MARKERS) or ["consent host in url"]
        return PageState("consent", tuple(evidence), url, title, status)

    if status is not None and int(status) >= 400:
        # Any other error status still means "Google did not give us content" — report it
        # rather than falling through to `unknown`.
        return PageState("http_error", (f"HTTP {int(status)}",), url, title, int(status))

    stripped = (html or "").strip()
    if len(stripped) < 200:
        return PageState("empty_page", (f"html length {len(stripped)}",), url, title, status)

    if any(marker in stripped for marker in _FEED_MARKERS):
        return PageState("results", ("feed element present",), url, title, status)

    if "APP_INITIALIZATION_STATE" in stripped:
        # Real Maps app shell, but no rendered feed: either the SPA had not finished
        # painting (timing) or Google changed the result markup (layout drift).
        return PageState(
            "app_shell", ("APP_INITIALIZATION_STATE present, no role=feed",), url, title, status
        )

    return PageState("unknown", ("no feed markup and no app state",), url, title, status)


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
    if state.kind == "rate_limited":
        code = state.status if state.status is not None else "429"
        return (
            f"Google rate-limited the request (HTTP {code}) — this is an external condition, "
            "NOT a parsing or provisioning failure: lower scrape concurrency, throttle "
            "submission rate, and retry later. Extraction cannot be reported as working "
            "while Google answers 429."
        )
    if state.kind == "http_error":
        return (
            f"Google answered HTTP {state.status} with no usable content — an external "
            "error, not a parser failure"
        )
    if state.kind == "blocked":
        return (
            "Google served a CAPTCHA / unusual-traffic page — the request was challenged, "
            "not answered. Reduce concurrency, add backoff between runs, and lower "
            "BULK_GLOBAL_CONCURRENCY / BULK_WORKSPACE_CONCURRENCY"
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
