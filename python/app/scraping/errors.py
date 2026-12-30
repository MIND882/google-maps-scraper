"""Typed errors for Google's transport-level answers (P12 hardening).

These exist so an *external* condition (Google throttling us) can never be confused with an
*internal* one (broken parser, missing browser, bad navigation). Classification only: no
retry, no proxy rotation and no CAPTCHA handling is added here or anywhere else.
"""

import httpx


class GoogleRateLimitedError(httpx.HTTPStatusError):
    """Google answered 429/503/504 to a Fast Mode request.

    Deliberately a subclass of ``httpx.HTTPStatusError``, so any existing
    ``except httpx.HTTPStatusError`` handler keeps working unchanged while callers that
    care can distinguish throttling from an ordinary HTTP error.
    """

    #: Machine-readable cause used by the API, the smoke test and the event stream.
    cause = "rate_limited"
    #: The operator-facing summary.
    hint = (
        "Google is throttling this egress IP: lower scrape concurrency and submission "
        "rate, and retry later"
    )

    def __init__(self, response: httpx.Response, *, keyword: str = "") -> None:
        target = f" for {keyword!r}" if keyword else ""
        super().__init__(
            f"Google Maps rate-limited the search request{target} (HTTP {response.status_code})",
            request=response.request,
            response=response,
        )


class GoogleBlockedError(RuntimeError):
    """Browser Mode was served a CAPTCHA / unusual-traffic page instead of content."""

    cause = "blocked_by_google"
    hint = "reduce concurrency and back off; do not attempt to bypass the challenge"

    def __init__(self, message: str, *, url: str = "", status: int | None = None) -> None:
        super().__init__(message)
        self.url = url
        self.status = status
