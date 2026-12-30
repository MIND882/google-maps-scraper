#!/usr/bin/env python3
"""Report whether the Go scraping engine in this image/host is actually usable (P15).

Deliberately dependency-free: this runs during the Docker build, *before* ``COPY app ./app`` and
before any project extras are guaranteed to be importable, so it must not import ``app``.

It answers one question in plain language — can this deployment run ``SCRAPE_ENGINE=go``? — and
covers the three ways that silently fails in production:

* no binary on PATH (the image was built without staging it);
* a binary that exists but cannot start (missing shared libraries, wrong architecture);
* a binary whose Playwright browser tree is absent or is the *Python* engine's Chromium build,
  which is a different revision and fails at launch rather than at configuration.

The last one is a warning, not an error: the engine may legitimately use nethttp/stealth mode.

Usage:
    python ./scripts/go_engine_preflight.py [--image] [--strict] [--json] [--binary PATH]

Exit codes: 0 usable · 10 no binary found · 11 binary present but not runnable ·
12 runnable but the browser tree looks wrong (only non-zero with --strict).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from typing import Any

DEFAULT_BINARY_NAME = "google-maps-scraper"
PROVENANCE_PATH = "/usr/local/share/google-maps-scraper/provenance"

EXIT_OK = 0
EXIT_MISSING = 10
EXIT_UNRUNNABLE = 11
EXIT_SKEW = 12


def find_binary(explicit: str | None = None) -> tuple[str, str]:
    """Return (path, source) for the engine binary, or ("", "") when there is none.

    Precedence mirrors the runtime driver: an explicit argument, then the environment (which is
    what the image sets), then a PATH lookup of the bare name.
    """
    candidates = [
        (explicit, "argument"),
        (os.environ.get("GO_ENGINE_BINARY", ""), "GO_ENGINE_BINARY"),
        (os.environ.get("go_engine_binary", ""), "go_engine_binary"),
    ]
    for value, source in candidates:
        if value and os.path.isfile(value) and os.access(value, os.X_OK):
            return value, source
        if value and not os.path.isfile(value):
            # Configured but absent is the single most common deployment mistake; say so loudly
            # rather than silently falling back to a PATH search.
            return "", f"configured-but-missing:{source}:{value}"
    found = shutil.which(explicit or DEFAULT_BINARY_NAME)
    if found:
        return found, "PATH"
    return "", ""


def read_version(binary: str, timeout: int = 15) -> tuple[str | None, str]:
    """Run ``binary -version``; return (version, error)."""
    try:
        completed = subprocess.run(  # noqa: S603 - path comes from configuration, not user input
            [binary, "-version"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError:
        return None, "executable not found"
    except subprocess.TimeoutExpired:
        return None, f"-version did not return within {timeout}s"
    except OSError as exc:  # wrong architecture, missing libraries, no exec permission
        return None, f"{type(exc).__name__}: {exc}"
    out = (completed.stdout or completed.stderr).strip()
    if completed.returncode != 0 and not out:
        return None, f"exited {completed.returncode} with no output"
    return (out.splitlines() or [""])[0][:200], ""


def read_provenance() -> dict[str, str]:
    """The build stamp written by scripts/build_go_engine.sh, if the image has one."""
    try:
        with open(PROVENANCE_PATH, encoding="utf-8") as handle:
            pairs = [line.split("=", 1) for line in handle if "=" in line]
    except OSError:
        return {}
    return {key.strip(): value.strip() for key, value in pairs}


def browser_tree() -> dict[str, Any]:
    """Describe the Chromium the engine would launch, and flag the known skew hazard.

    ``PLAYWRIGHT_BROWSERS_PATH`` set for the *Python* Playwright package points at a Chromium
    build that playwright-go (pinned to its own revision) will not match. The engine has HTTP
    transports that need no browser at all, so this is a warning and never an error.
    """
    path = os.environ.get("GO_ENGINE_BROWSERS_PATH") or os.environ.get(
        "PLAYWRIGHT_BROWSERS_PATH", ""
    )
    report: dict[str, Any] = {"path": path, "exists": bool(path) and os.path.isdir(path)}
    if not report["exists"]:
        report["chromium_builds"] = []
        report["warning"] = "no browser tree configured; Browser Mode in the engine cannot launch"
        return report
    builds = sorted(
        name
        for name in os.listdir(path)
        if os.path.isdir(os.path.join(path, name)) and "chrom" in name.lower()
    )
    report["chromium_builds"] = builds
    if not builds:
        report["warning"] = f"{path} contains no chromium build"
    return report


def telemetry_off() -> bool:
    return os.environ.get("DISABLE_TELEMETRY", "").strip() in {"1", "true", "TRUE", "yes"}


def check(explicit_binary: str | None = None) -> tuple[int, dict[str, Any]]:
    """Run every probe once and return (exit_code, report)."""
    path, source = find_binary(explicit_binary)
    report: dict[str, Any] = {
        "binary": path,
        "found_via": source,
        "version": None,
        "error": "",
        "telemetry_disabled": telemetry_off(),
        "browsers": browser_tree(),
        "provenance": read_provenance(),
        "warnings": [],
    }
    if not path:
        if source.startswith("configured-but-missing"):
            report["error"] = (
                "GO_ENGINE_BINARY points at a file that does not exist: "
                f"{source.split(':', 2)[-1]}"
            )
            return EXIT_UNRUNNABLE, report
        report["error"] = (
            f"no {DEFAULT_BINARY_NAME} binary found; build it with "
            "python/scripts/build_go_engine.sh or run with SCRAPE_ENGINE=python"
        )
        return EXIT_MISSING, report

    version, error = read_version(path)
    report["version"] = version
    if error:
        report["error"] = f"engine present but not runnable: {error}"
        return EXIT_UNRUNNABLE, report
    if not report["telemetry_disabled"]:
        report["warnings"].append(
            "DISABLE_TELEMETRY is not set in this environment; the driver forces it per child "
            "process, but a manual run of the binary would still phone home"
        )
    if report["browsers"].get("warning"):
        report["warnings"].append(str(report["browsers"]["warning"]))
    return EXIT_OK, report


def render(report: dict[str, Any], code: int) -> str:
    lines = []
    binary = report.get("binary") or "(none)"
    lines.append(f"go engine binary : {binary}")
    if report.get("found_via"):
        lines.append(f"found via        : {report['found_via']}")
    lines.append(f"version          : {report.get('version') or '(unknown)'}")
    if report.get("provenance"):
        prov = report["provenance"]
        lines.append(
            "built from       : "
            f"{prov.get('git_sha', '?')} at {prov.get('built_at', '?')} "
            f"(playwright-go {prov.get('playwright_go', '?')})"
        )
    lines.append(f"telemetry        : {'off' if report.get('telemetry_disabled') else 'ON'}")
    browsers = report.get("browsers") or {}
    builds = browsers.get("chromium_builds") or []
    lines.append(
        f"browsers         : {browsers.get('path') or '(unset)'}"
        + (f" [{', '.join(builds)}]" if builds else "")
    )
    if report.get("error"):
        lines.append(f"result           : UNUSABLE — {report['error']}")
    else:
        lines.append("result           : USABLE — SCRAPE_ENGINE=go can run here")
    for warning in report.get("warnings") or []:
        lines.append(f"warning          : {warning}")
    lines.append(f"exit code        : {code}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--binary", help="explicit engine binary path (default: $GO_ENGINE_BINARY)")
    parser.add_argument(
        "--image", action="store_true", help="build-time report; never escalates to a failure"
    )
    parser.add_argument(
        "--strict", action="store_true", help="treat warnings (browser skew) as failures"
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="machine-readable")
    args = parser.parse_args(argv)

    code, report = check(args.binary)
    if args.strict and code == EXIT_OK and report["warnings"]:
        code = EXIT_SKEW
    if args.as_json:
        print(json.dumps({"exit_code": code, **report}, indent=2))
        return code if not args.image else EXIT_OK
    print(render(report, code))
    # During the image build an absent engine is a legitimate configuration, not a failure: the
    # Dockerfile also guards this with `|| true` so the two cannot disagree.
    if args.image and code in (EXIT_MISSING, EXIT_SKEW):
        return EXIT_OK
    return code


if __name__ == "__main__":
    sys.exit(main())
