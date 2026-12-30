#!/usr/bin/env python3
"""Prove Chromium really launches and renders — not merely that it imports.

Used in two places:
  * ``Dockerfile`` (``RUN python ./scripts/browser_selfcheck.py``) so an image where
    Browser Mode is broken cannot be built at all;
  * operators, via ``docker compose exec api python scripts/browser_selfcheck.py``.

Needs no network: the page is injected with ``set_content``, which still exercises the
browser process, the CDP connection, layout, DOM querying and ``page.evaluate`` (the same
mechanism ``place_browser`` uses to read ``APP_INITIALIZATION_STATE``).

Run ``scripts/playwright_preflight.py`` first if this reports a driver/library problem.

Exit codes: 0 ok, 2 playwright missing, 3 chromium binary missing,
4 chromium launch failed, 5 render/evaluate failed, 6 node driver cannot start,
7 application package not importable (build-context / PYTHONPATH problem, not a browser
problem — keep this distinct so an import-path failure is never misread as Playwright).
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


def check(playwright: object, browser_module: object) -> int:
    """Launch Chromium and prove it renders. ``playwright`` is a live session.

    ``browser_module`` is the already-imported ``app.scraping.browser``: importing it here
    would hide an application import-path failure behind a browser error message.
    """
    launch_chromium = browser_module.launch_chromium  # type: ignore[attr-defined]
    BrowserUnavailableError = browser_module.BrowserUnavailableError  # type: ignore[assignment]
    chromium_launch_args = browser_module.chromium_launch_args  # type: ignore[attr-defined]

    print(f"launch args: {chromium_launch_args()}")
    print(f"PLAYWRIGHT_BROWSERS_PATH={os.environ.get('PLAYWRIGHT_BROWSERS_PATH', '<unset>')}")

    try:
        executable = playwright.chromium.executable_path  # type: ignore[attr-defined]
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
        browser = launch_chromium(playwright.chromium)  # type: ignore[attr-defined]
    except BrowserUnavailableError as exc:
        return fail(4, f"chromium failed to launch ({exc.cause}): {exc.hint}")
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


def main() -> int:
    # Resolve the application package FIRST, before any browser work: a build-context or
    # PYTHONPATH problem must be reported as such, not as "Playwright could not start".
    try:
        from app.scraping import browser as browser_module
    except ImportError as exc:
        return fail(
            7,
            f"application package not importable ({exc}) — the image must COPY app/ "
            f"before this check runs and set PYTHONPATH=/app "
            f"(script root: {ROOT}, cwd: {Path.cwd()}, sys.path[0]: {sys.path[0]})",
        )

    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        return fail(2, f"playwright package not installed ({exc}) — pip install '.[scraping]'")

    try:
        with sync_playwright() as playwright:
            return check(playwright, browser_module)
    except Exception as exc:  # noqa: BLE001 - the driver itself failed to start
        text = str(exc)
        if "error while loading shared libraries" in text.lower() or "libatomic" in text.lower():
            return fail(
                6,
                f"Playwright Node driver cannot start: {text.splitlines()[0][:200]} — "
                "fix with `apt-get install -y --no-install-recommends libatomic1 libstdc++6` "
                "BEFORE any playwright command (see scripts/playwright_preflight.py)",
            )
        return fail(6, f"Playwright session could not start: {text.splitlines()[0][:200]}")


if __name__ == "__main__":
    raise SystemExit(main())
