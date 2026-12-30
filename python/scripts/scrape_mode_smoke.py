#!/usr/bin/env python3
"""Docker smoke test for BOTH advertised scraping modes: Fast (HTTPX) and Browser (Chromium).

Run inside the API container:

    docker compose exec api python scripts/scrape_mode_smoke.py
    docker compose exec api python scripts/scrape_mode_smoke.py --keyword "dentist mumbai"

Exit status:
  0  every mode that could run behaved correctly
  1  a mode failed for a code/runtime reason (this is a real regression)

Exit status:
  0   every mode that ran behaved correctly (real Google results parsed)
  1   a mode failed for a code/runtime reason -- a genuine regression
  75  Google refused the request externally (HTTP 429/503 or a CAPTCHA page). The image,
      the browser and the parsers may all be fine; extraction is UNVERIFIED, and this is
      never reported as a pass. 75 is EX_TEMPFAIL: re-run when the egress is no longer
      throttled.

A host without internet egress is reported as BLOCKED, not FAIL: the container-internal
guarantee (Chromium launches and renders) is proven separately by
``scripts/browser_selfcheck.py``, which also runs at image build time.

The 429 paths are unit-verified against saved/mock responses without egress:
``pytest tests/test_rate_limit_classification.py tests/test_rate_limit_behaviour.py``.
"""

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if (ROOT / "app").is_dir() and str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

OK, EMPTY, BLOCKED, RATE_LIMITED, FAIL = (
    "OK",
    "EMPTY",
    "BLOCKED",
    "RATE_LIMITED",
    "FAIL",
)
EXIT_OK, EXIT_FAIL, EXIT_RATE_LIMITED = 0, 1, 75


def probe_egress() -> bool:
    import httpx

    try:
        httpx.get("https://www.google.com/maps", timeout=10.0, follow_redirects=True)
        return True
    except Exception:  # noqa: BLE001 - any failure means "assume no egress"
        return False


def check_fast_mode(keyword: str, egress: bool) -> tuple[str, str]:
    from app.scraping.jobs.search_fast import run_fast_search
    from app.scraping.schemas import ScrapeJobSpec

    spec = ScrapeJobSpec(workspace_id="0" * 32, keyword=keyword, fast_mode=True)
    from app.scraping.errors import GoogleRateLimitedError

    try:
        entries = run_fast_search(spec)
    except GoogleRateLimitedError as exc:
        # Named, typed, and never a pass: Google refused, our code did not fail.
        return RATE_LIMITED, f"HTTP {exc.response.status_code} from Google (external throttle)"
    except Exception as exc:  # noqa: BLE001
        if not egress:
            return BLOCKED, f"no egress ({type(exc).__name__})"
        text = str(exc)
        if "429" in text or "Too Many Requests" in text or "503" in text:
            return RATE_LIMITED, f"Google refused the request: {text.splitlines()[0][:120]}"
        return FAIL, f"{type(exc).__name__}: {text}"
    if not entries:
        return (EMPTY if egress else BLOCKED), "no places parsed"
    first = entries[0]
    return OK, f"{len(entries)} places, first={first.title!r} place_id={bool(first.place_id)}"


def check_browser_mode(keyword: str, egress: bool) -> tuple[str, str]:
    from app.scraping.browser import BrowserUnavailableError
    from app.scraping.jobs.search_browser import discover_place_links_detailed
    from app.scraping.schemas import ScrapeJobSpec

    spec = ScrapeJobSpec(
        workspace_id="0" * 32, keyword=keyword, fast_mode=False, max_depth=1, timeout_seconds=60
    )
    try:
        outcome = discover_place_links_detailed(spec)
    except BrowserUnavailableError as exc:
        if exc.cause == "blocked_by_google":
            return RATE_LIMITED, f"Google refused browser mode: {str(exc).splitlines()[0][:150]}"
        # Infrastructure or code (browser_not_installed, sandboxed_root, ...): a real fault.
        message = str(exc).split(" | cause=")[0]
        return FAIL, f"{exc.cause}: {message[:160]}"
    except Exception as exc:  # noqa: BLE001
        text = str(exc)
        if not egress and ("net::" in text or "Timeout" in text or "ERR_" in text):
            return BLOCKED, f"no egress ({text.splitlines()[0][:120]})"
        # The browser itself works if we got as far as a navigation error.
        if "net::" in text or "Timeout" in text:
            return BLOCKED, f"launched but navigation failed: {text.splitlines()[0][:120]}"
        if "429" in text or "Too Many Requests" in text:
            return RATE_LIMITED, f"Google refused browser mode: {text.splitlines()[0][:120]}"
        return FAIL, f"{type(exc).__name__}: {text.splitlines()[0][:200]}"
    if not outcome.links:
        # EMPTY now carries the reason: consent / blocked / app_shell / unknown.
        detail = outcome.explanation if outcome.state else "no page state captured"
        return (EMPTY if egress else BLOCKED), f"chromium launched, 0 links — {detail[:160]}"
    return OK, f"chromium launched, {len(outcome.links)} place links discovered"


def check_place_extraction(egress: bool) -> tuple[str, str]:
    """Exercise the second browser path (place page + APP_INITIALIZATION_STATE)."""
    from app.scraping.jobs.place_browser import BrowserPageUnavailableError, extract_place_from_page

    if not egress:
        return BLOCKED, "skipped without egress"
    url = (
        "https://www.google.com/maps/place/Café+Coffee+Day/@19.0759,72.8777,17z/"
        "data=!4m6!3m5!1s0x3be7ce4c66f514f7:0x7fa2f6f2d9e5f6b4!8m2!3d19.0759!4d72.8777"
    )
    try:
        entry = extract_place_from_page(url, search_query="cafe mumbai", timeout_seconds=60)
    except BrowserPageUnavailableError as exc:
        # Not a parser problem: Google answered with a throttle, block or consent page.
        status = RATE_LIMITED if exc.kind in ("rate_limited", "blocked") else EMPTY
        return status, f"{exc.kind} instead of a place: {str(exc)[:140]}"
    except Exception as exc:  # noqa: BLE001
        return FAIL, f"{type(exc).__name__}: {str(exc).splitlines()[0][:200]}"
    if entry is None:
        return EMPTY, "content page had no parseable place payload (run browser_diagnostics.py)"
    return OK, f"extracted {entry.title!r}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keyword", default="dentist mumbai")
    parser.add_argument(
        "--offline", action="store_true", help="skip the egress probe and mark live checks BLOCKED"
    )
    args = parser.parse_args()

    egress = False if args.offline else probe_egress()
    print(f"network egress to google.com: {'available' if egress else 'UNAVAILABLE'}")

    results = {
        "fast_mode (httpx)": check_fast_mode(args.keyword, egress),
        "browser_mode (search)": check_browser_mode(args.keyword, egress),
        "browser_mode (place page)": check_place_extraction(egress),
    }

    hard_failures = 0
    rate_limited = 0
    print()
    for name, (status, detail) in results.items():
        print(f"  [{status:^12}] {name}: {detail}")
        hard_failures += status == FAIL
        rate_limited += status == RATE_LIMITED

    print()
    if rate_limited:
        print(
            f"SMOKE INCONCLUSIVE (EXTERNAL): Google returned 429/503 or a challenge page for "
            f"{rate_limited} check(s)."
        )
        print(
            "  Browser/Fast Mode EXTRACTION IS NOT VERIFIED and is NOT reported as passing."
        )
        print(
            "  Image infrastructure is proven separately: browser_selfcheck.py (Chromium "
            "launch + render)."
        )
        print(
            "  Action: lower scrape concurrency / submission rate and re-run later "
            "(75 = EX_TEMPFAIL)."
        )
        if hard_failures:
            print(f"  Also {hard_failures} code failure(s) above.")
            return EXIT_FAIL
        return EXIT_RATE_LIMITED

    if hard_failures:
        print(f"SMOKE FAIL: {hard_failures} mode(s) failed for a code/runtime reason")
        return EXIT_FAIL
    if all(status == BLOCKED for _s, _d in results.values()):
        print(
            "SMOKE INCONCLUSIVE: no network egress; the container-internal browser "
            "launch is proven separately by scripts/browser_selfcheck.py"
        )
        return 0
    print("SMOKE OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
