#!/usr/bin/env python3
"""Capture the real page state behind a Browser Mode EMPTY result.

Run it inside the API container so the diagnosis comes from Google's actual response and
not from anyone's guess about the current layout:

    docker compose exec api python scripts/browser_diagnostics.py --mode search \
        --keyword "dentist mumbai" --out /tmp/diag
    docker compose exec api python scripts/browser_diagnostics.py --mode place \
        --url "https://www.google.com/maps/place/..." --out /tmp/diag

Writes <out>/{page.html, page.png, report.json} and prints a verdict for each candidate
cause: consent interstitial, CAPTCHA/rate limit, app shell without a rendered feed
(timing), or a genuinely changed result markup. Also dumps the shape of
window.APP_INITIALIZATION_STATE, which is what tells you whether the place payload moved.
"""

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if (ROOT / "app").is_dir() and str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Candidate selectors, current and historical, so a layout change is *observed* rather than
# assumed. A count of 0 for every one of these is the evidence for "markup changed".
SELECTOR_BATTERY = [
    'div[role=feed] div[jsaction] > a',
    'div[role=feed] a[href*="/maps/place/"]',
    'div[role=feed] a.hfpxzc',
    'a[href*="/maps/place/"]',
    'div.Nv2PK a',
    'c-wiz div[jsaction] > a',
]

STATE_PROBE_JS = """
() => {
  const state = window.APP_INITIALIZATION_STATE;
  if (!state) return {present: false};
  const node = (value, depth) => {
    if (Array.isArray(value)) {
      return {type: 'array', length: value.length,
              items: depth > 0 ? value.slice(0, 12).map(v => node(v, depth - 1)) : undefined};
    }
    if (value && typeof value === 'object') {
      return {type: 'object', keys: Object.keys(value).slice(0, 20)};
    }
    if (typeof value === 'string') {
      return {type: 'string', length: value.length, head: value.slice(0, 16)};
    }
    return {type: value === null ? 'null' : typeof value};
  };
  const out = {present: true, top: node(state, 1)};
  const s3 = state[3];
  if (s3 && typeof s3 === 'object') {
    const scan = {};
    const keys = Array.isArray(s3) ? s3.map((_, i) => i) : Object.keys(s3);
    for (const key of keys) {
      const arr = s3[key];
      if (!Array.isArray(arr)) { scan[key] = node(arr, 0); continue; }
      const hits = [];
      for (let i = 0; i < Math.min(arr.length, 12); i++) {
        const v = arr[i];
        if (typeof v === 'string' && v.startsWith(")]}'")) hits.push(i);
      }
      scan[key] = {type: 'array', length: arr.length, xssiStringAt: hits};
    }
    out.state3 = scan;
  }
  return out;
}
"""


def probe(page: Any, label: str, out_dir: Path, status: int | None = None) -> dict[str, Any]:
    html = page.content()
    (out_dir / f"{label}.html").write_text(html, encoding="utf-8")
    try:
        page.screenshot(path=str(out_dir / f"{label}.png"), full_page=False)
    except Exception as exc:  # noqa: BLE001
        print(f"  screenshot skipped: {type(exc).__name__}")

    from app.scraping.diagnostics import classify_page, describe, summarize_html

    state = classify_page(page.url, page.title(), html, status)
    selector_counts = {}
    for selector in SELECTOR_BATTERY:
        try:
            selector_counts[selector] = page.locator(selector).count()
        except Exception:  # noqa: BLE001
            selector_counts[selector] = -1

    report: dict[str, Any] = {
        "label": label,
        "final_url": page.url,
        "title": page.title(),
        "page_kind": state.kind,
        "http_status": state.status,
        "rate_limited": state.is_rate_limited,
        "verdict": describe(state),
        "html_summary": summarize_html(html),
        "selector_counts": selector_counts,
        "app_initialisation_state": page.evaluate(STATE_PROBE_JS),
    }
    print(f"\n--- {label} ---")
    print(f"  url      : {report['final_url'][:120]}")
    print(f"  title    : {report['title'][:100]}")
    print(f"  page kind: {report['page_kind']}")
    print(f"  verdict  : {report['verdict']}")
    print(f"  html     : {report['html_summary']}")
    print("  selectors:")
    for selector, count in selector_counts.items():
        print(f"    {count:>4}  {selector}")
    print(f"  APP_INITIALIZATION_STATE: {json.dumps(report['app_initialisation_state'])[:600]}")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("search", "place"), required=True)
    parser.add_argument("--keyword", default="dentist mumbai")
    parser.add_argument("--url", default="")
    parser.add_argument("--lang", default="en")
    parser.add_argument("--out", default="/tmp/browser-diagnostics")
    parser.add_argument("--headed", action="store_true")
    parser.add_argument(
        "--no-context",
        action="store_true",
        help="use browser.new_page() instead of a locale/UA context "
        "(reproduces the old behaviour for comparison)",
    )
    args = parser.parse_args()

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        print(f"FAIL: playwright not installed ({exc})", file=sys.stderr)
        return 2

    from app.scraping.browser import launch_chromium, new_browser_context
    from app.scraping.jobs.search_browser import build_maps_search_url
    from app.scraping.schemas import ScrapeJobSpec

    if args.mode == "search":
        spec = ScrapeJobSpec(workspace_id="0" * 32, keyword=args.keyword, lang=args.lang)
        url = args.url or build_maps_search_url(spec)
    else:
        url = args.url
        if not url:
            print("FAIL: --mode place requires --url", file=sys.stderr)
            return 2

    responses: list[dict[str, Any]] = []
    with sync_playwright() as p:
        browser = launch_chromium(p.chromium, headless=not args.headed)
        context = (
            browser.new_page()
            if args.no_context
            else new_browser_context(browser, lang=args.lang)
        )
        page = context if args.no_context else context.new_page()
        try:
            main_response = page.goto(url, wait_until="domcontentloaded", timeout=60_000)
            if main_response is not None:
                responses.append(
                    {
                        "url": main_response.url,
                        "status": main_response.status,
                        "headers": {
                            k: v
                            for k, v in list(main_response.headers.items())
                            if k.lower() in ("content-type", "location", "server", "set-cookie")
                        },
                    }
                )
                print(f"main document: HTTP {main_response.status} {main_response.url[:120]}")

            goto_status = getattr(main_response, "status", None) if main_response else None
            report = probe(page, "at_domcontentloaded", out_dir, goto_status)

            # Give the SPA time to paint, then re-probe: the difference between these two
            # captures IS the timing hypothesis, measured instead of argued.
            page.wait_for_timeout(8000)
            report_late = probe(page, "after_8s_wait", out_dir, goto_status)

            (out_dir / "report.json").write_text(
                json.dumps(
                    {
                        "requested_url": url,
                        "responses": responses,
                        "reports": [report, report_late],
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )

            print("\n=== CONCLUSION ===")
            if report_late["page_kind"] == "consent":
                print("Consent interstitial: set BROWSER_CONSENT_COOKIE or expect empty results.")
            elif report_late["page_kind"] == "blocked":
                print("Blocked by Google (CAPTCHA/rate limit): reduce concurrency "
                      "or change the egress IP.")
            elif any(count > 0 for count in report_late["selector_counts"].values()):
                print("Feed IS present after waiting: earlier EMPTY was a timing/navigation issue.")
            elif report_late["page_kind"] == "app_shell":
                print("App shell only, feed still absent after 8s: the result markup changed, "
                      "or this egress gets a gated variant.")
            else:
                print("Unrecognised page state: inspect page.html captured in", out_dir)
            print(f"Evidence written to {out_dir}/ (page.html, page.png, report.json)")
        finally:
            if args.no_context:
                page.close()
            else:
                context.close()
            browser.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
