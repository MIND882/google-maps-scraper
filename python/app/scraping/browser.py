"""Container-safe Chromium launching for browser-mode scraping (P12 hardening).

Why this module exists
----------------------
``p.chromium.launch(headless=True)`` with default options fails inside the API
container for two independent reasons that are easy to miss:

1. The image runs as **root**, and Chromium refuses to start as root unless
   ``--no-sandbox`` is passed.
2. Docker gives ``/dev/shm`` 64 MB by default, which makes Chromium tabs crash
   during page loads (``--disable-dev-shm-usage`` moves the shared memory files).

Both are solved here rather than at each call site, so search mode and place
extraction stay consistent, and so a developer running outside a container keeps
Chromium's sandbox enabled (we only disable it when we detect root/container).

Nothing in this module imports Playwright at import time: fast mode (HTTPX) must
keep working even in images where the optional ``[scraping]`` extra is absent.
"""

import os
from pathlib import Path
from typing import Any

from app.core.config import get_settings

_MISSING_PACKAGE = "No module named 'playwright'"


class BrowserUnavailableError(RuntimeError):
    """Raised when Chromium cannot be launched, with an actionable remediation hint."""

    def __init__(self, message: str, *, cause: str, hint: str) -> None:
        super().__init__(f"{message} | cause={cause} | fix={hint}")
        self.cause = cause
        self.hint = hint


def running_as_root() -> bool:
    geteuid = getattr(os, "geteuid", None)
    return bool(geteuid and geteuid() == 0)


def in_container() -> bool:
    """Detect Docker/Podman/Kubernetes-style isolation without relying on env vars."""
    if Path("/.dockerenv").exists() or Path("/run/.containerenv").exists():
        return True
    try:
        cgroup = Path("/proc/self/cgroup").read_text(encoding="utf-8")
    except OSError:
        return False
    return any(token in cgroup for token in ("docker", "kubepods", "containerd", "lxc"))


def no_sandbox_requested() -> bool:
    """Whether Chromium's sandbox must be disabled in this environment."""
    override = get_settings().browser_no_sandbox
    if override is not None:
        return override
    # Auto-detect: root (the API image default) or a detected container. Outside both,
    # the sandbox stays enabled so local development keeps its protection.
    return running_as_root() or in_container()


def chromium_launch_args() -> list[str]:
    """Chromium command-line arguments for this environment."""
    settings = get_settings()
    args: list[str] = []
    if no_sandbox_requested():
        args.append("--no-sandbox")
    if settings.browser_disable_dev_shm:
        args.append("--disable-dev-shm-usage")
    args.extend(["--disable-gpu", "--no-first-run", "--no-default-browser-check"])
    return args


def browser_executable_path() -> str | None:
    """Explicit Chromium path override, if configured (BROWSER_EXECUTABLE_PATH)."""
    path = get_settings().browser_executable_path
    return path or None


# Mirrors the UA that Fast Mode (search_fast.run_fast_search) already sends. Playwright's
# headless shell otherwise announces "HeadlessChrome" and sends no Accept-Language at all,
# which changes what Google renders (consent interstitials and stripped result lists are
# both far more likely) — the browser path was requesting a different page than fast mode.
DEFAULT_BROWSER_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

_LOCALES = {
    "en": "en-US",
    "de": "de-DE",
    "fr": "fr-FR",
    "es": "es-ES",
    "it": "it-IT",
    "pt": "pt-BR",
    "nl": "nl-NL",
    "pl": "pl-PL",
    "tr": "tr-TR",
    "id": "id-ID",
    "hi": "en-IN",
    "ja": "ja-JP",
    "ko": "ko-KR",
    "zh": "zh-CN",
}


def browser_locale(lang: str) -> str:
    base = (lang or "en").split("-")[0].lower()
    return _LOCALES.get(base, f"{base}-{base.upper()}")


def browser_user_agent() -> str | None:
    """UA to present, or None to keep Playwright's default (BROWSER_USER_AGENT='')."""
    settings = get_settings()
    configured = settings.browser_user_agent
    if configured is None:
        return DEFAULT_BROWSER_USER_AGENT
    return configured or None


def new_browser_context(browser, *, lang: str = "en"):  # noqa: ANN001, ANN201 - Playwright Browser
    """Create a browser context that requests the same page variant fast mode requests.

    A context (rather than ``browser.new_page()``) is what carries locale, Accept-Language,
    UA and the consent cookie, and it is also the only place storage_state can be set.
    """
    settings = get_settings()
    kwargs: dict[str, Any] = {
        "locale": browser_locale(lang),
        "timezone_id": settings.browser_timezone_id or "UTC",
        "extra_http_headers": {"Accept-Language": f"{lang},en;q=0.9"},
        "viewport": {"width": 1440, "height": 900},
    }
    user_agent = browser_user_agent()
    if user_agent:
        kwargs["user_agent"] = user_agent
    consent = settings.consent_cookie_dict()
    if consent:
        kwargs["storage_state"] = {"cookies": [consent], "origins": []}
    return browser.new_context(**kwargs)


def classify_launch_error(message: str) -> tuple[str, str]:
    """Map a raw Playwright failure onto (cause, fix) guidance."""
    text = (message or "").lower()

    if "no module named 'playwright'" in text:
        return (
            "playwright_not_installed",
            "pip install '.[scraping]' (the API image installs it via "
            '`RUN pip install ".[scraping]"` — rebuild the image)',
        )
    if "executable doesn't exist" in text or "please run the following command" in text:
        return (
            "browser_not_installed",
            "python -m playwright install --with-deps chromium "
            "(or: docker compose build --no-cache api)",
        )
    if "driver/node" in text or "playwright/driver" in text:
        if "libatomic" in text or "error while loading shared libraries" in text:
            return (
                "node_driver_unusable",
                "the bundled Playwright Node driver cannot start; install its libraries "
                "with apt BEFORE any playwright command: "
                "`apt-get install -y --no-install-recommends libatomic1 libstdc++6` "
                "(the image does this; `--with-deps` cannot self-heal it)",
            )
    if "error while loading shared libraries" in text:
        missing = message.strip().splitlines()[-1] if message.strip() else message
        return (
            "missing_os_libraries",
            f"install Chromium's system libraries: "
            f'`playwright install-deps chromium` inside the image ({missing})',
        )
    if "without --no-sandbox" in text or "running as root" in text:
        return (
            "sandbox_denied",
            "launching as root requires --no-sandbox; set BROWSER_NO_SANDBOX=true "
            "or run the worker as a non-root user",
        )
    if (
        "crashed" in text
        or "target page, context or browser has been closed" in text
        or "out of memory" in text
        or "sigbus" in text
        or "sigsegv" in text
    ):
        return (
            "browser_crashed",
            "usually a too-small /dev/shm: keep BROWSER_DISABLE_DEV_SHM=true "
            "or start the container with --shm-size=1g",
        )
    if "timeout" in text:
        return ("launch_timeout", "raise BROWSER_LAUNCH_TIMEOUT_MS")
    return ("unknown", f"inspect the original error: {message[:200]}")


def launch_chromium(
    browser_type: Any,
    *,
    headless: bool | None = None,
    extra_args: list[str] | None = None,
) -> Any:
    """Launch Chromium through Playwright with container-safe options.

    ``browser_type`` is ``playwright.chromium`` from a live session; it is passed in so
    this module never imports Playwright (keeping fast mode usable without the extra).
    """
    settings = get_settings()
    args = chromium_launch_args()
    if extra_args:
        args = args + [a for a in extra_args if a not in args]

    kwargs: dict[str, Any] = {
        "headless": settings.browser_headless if headless is None else headless,
        "args": args,
    }
    executable = browser_executable_path()
    if executable:
        kwargs["executable_path"] = executable
    if settings.browser_launch_timeout_ms > 0:
        kwargs["timeout"] = settings.browser_launch_timeout_ms

    try:
        return browser_type.launch(**kwargs)
    except Exception as exc:  # noqa: BLE001 - reclassified below
        cause, hint = classify_launch_error(str(exc))
        summary = str(exc).splitlines()[0][:400] if str(exc) else "launch failed"
        raise BrowserUnavailableError(summary, cause=cause, hint=hint) from exc


def chromium_version(browser_type: Any) -> str:
    """Best-effort version string; never raises (used for diagnostics only)."""
    try:
        return str(browser_type.executable_path)
    except Exception:  # noqa: BLE001
        return "unknown"


def missing_package_error() -> BrowserUnavailableError:
    """Error for images built without the optional scraping extra."""
    return BrowserUnavailableError(
        _MISSING_PACKAGE,
        cause="playwright_not_installed",
        hint="pip install '.[scraping]' and rebuild the image",
    )


__all__ = [
    "BrowserUnavailableError",
    "browser_executable_path",
    "chromium_launch_args",
    "chromium_version",
    "classify_launch_error",
    "in_container",
    "launch_chromium",
    "missing_package_error",
    "no_sandbox_requested",
    "running_as_root",
]
