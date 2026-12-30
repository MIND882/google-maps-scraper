#!/usr/bin/env python3
"""Prove Chromium really launches and renders — not merely that it imports.

Used in two places:
  * ``Dockerfile`` (``RUN python ./scripts/browser_selfcheck.py``) so an image where
    Browser Mode is broken cannot be built at all;
  * operators, via ``docker compose exec api python scripts/browser_selfcheck.py``.

Needs no network: the page is injected with ``set_content``, which still exercises the
browser process, the CDP connection, layout, DOM querying and ``page.evaluate`` (the same
mechanism ``place_browser`` uses to read ``APP_INITIALIZATION_STATE``).

Exit codes: 0 ok, 2 playwright missing, 3 chromium binary missing,
4 launch failed, 5 render/evaluate failed.
"""

import os
import sys
from pathlib import Path

# Allow running from /app in the image as well as from the python/ project root.
ROOT = Path(__file__).resolve().parents[1]
if (ROOT / "app").is_dir() and str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def fail(code: int, message: str) -> int:
    print(f"SELF-CHECK FAIL: {message}", file=sys.stderr)
    return code


def main() -> int:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        return fail(2, f"playwright package not installed ({exc}) — pip install '.[scraping]'")

    from app.scraping.browser import chromium_launch_args, launch_chromium

    args = chromium_launch_args()
    print(f"launch args: {args}")
    print(f"PLAYWRIGHT_BROWSERS_PATH={os.environ.get('PLAYWRIGHT_BROWSERS_PATH', '<unset>')}")

    with sync_playwright() as playwright:
        try:
            executable = playwright.chromium.executable_path
        except Exception as exc:  # noqa: BLE001
            return fail(3, f"cannot resolve chromium executable: {exc}")

        print(f"chromium executable: {executable}")
        if not Path(executable).exists():
            return fail(
                3,
                f"chromium binary missing at {executable} — "
                "run: python -m playwright install --with-deps chromium",
            )

        try:
            browser = launch_chromium(playwright.chromium)
        except Exception as exc:  # noqa: BLE001
            return fail(4, f"chromium failed to launch: {exc}")

        try:
            version = browser.version
            page = browser.new_page()
            page.set_content(
                "<html><head><title>LeadPulse Browser OK</title></head>"
                "<body><h1 id='probe'>rendered</h1></body></html>"
            )
            title = page.title()
            text = page.locator("#probe").text_content()
            evaluated = page.evaluate("() => document.getElementById('probe').tagName")
            if title != "LeadPulse Browser OK" or text != "rendered" or evaluated != "H1":
                return fail(
                    5,
                    f"page rendered incorrectly (title={title!r} text={text!r} eval={evaluated!r})",
                )
            page.close()
        except Exception as exc:  # noqa: BLE001
            return fail(5, f"page render/evaluate failed: {exc}")
        finally:
            browser.close()

    print(f"SELF-CHECK OK playwright-chromium={version} executable={executable}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
