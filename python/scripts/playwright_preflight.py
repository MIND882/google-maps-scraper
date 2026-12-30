#!/usr/bin/env python3
"""Prove Playwright's bundled Node driver can actually start.

Why this exists
---------------
``python -m playwright install --with-deps chromium`` does not know the Chromium
package list in Python: it *executes the bundled Node driver* to ask it. The driver is
``playwright/driver/node``, a native ELF binary that links ``libatomic.so.1``. Debian's
``python:*-slim`` images do not ship libatomic, so on a slim base the driver cannot
start, and ``--with-deps`` therefore cannot install the library it needs — a
self-blocking bootstrap:

    playwright/driver/node: error while loading shared libraries: libatomic.so.1

The fix must happen with plain ``apt-get`` *before* any Playwright CLI command runs.
This script turns that confusing failure into an explicit, actionable build error and,
when it exits 0, proves the bootstrap prerequisite is satisfied.

Exit codes:
  0 driver starts and every required shared library resolves
  2 playwright package missing
  3 driver node binary not found / not executable
  4 driver failed to start (message names the missing library and apt package)
"""

import ctypes
import platform
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if (ROOT / "app").is_dir() and str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Shared libraries the Playwright Node driver declares as NEEDED, mapped to the Debian
# package that provides each one. Everything except libatomic ships with the Debian
# base (libc6 / libgcc-s1), but we verify all of them so a future base-image change or
# an unexpected driver build fails loudly instead of mid-install.
LIBRARY_PACKAGES = {
    "libatomic.so.1": "libatomic1",
    "libstdc++.so.6": "libstdc++6",
    "libgcc_s.so.1": "libgcc-s1",
    "libc.so.6": "libc6",
    "libm.so.6": "libc6",
    "libdl.so.2": "libc6",
    "libpthread.so.0": "libc6",
}


def driver_node_path() -> Path | None:
    """Absolute path of Playwright's bundled Node binary, or None if unavailable."""
    try:
        import playwright
    except ImportError:
        return None
    candidate = Path(playwright.__file__).resolve().parent / "driver" / "node"
    return candidate if candidate.exists() else None


def missing_shared_libraries() -> list[str]:
    """NEEDED libraries that this process cannot load, using ctypes (no ldd needed)."""
    missing: list[str] = []
    for soname in LIBRARY_PACKAGES:
        try:
            ctypes.CDLL(soname)
        except OSError:
            missing.append(soname)
    return missing


def suggested_packages(missing: list[str]) -> list[str]:
    return sorted({LIBRARY_PACKAGES[lib] for lib in missing if lib in LIBRARY_PACKAGES})


def run_driver(node: Path, args: list[str] | None = None) -> tuple[int, str]:
    """Execute the driver binary; returns (returncode, combined output)."""
    try:
        proc = subprocess.run(
            [str(node), *(args or ["--version"])],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except FileNotFoundError:
        return 127, "driver binary not found"
    except subprocess.TimeoutExpired:
        return 124, "driver did not respond within 60s"
    return proc.returncode, (proc.stdout + proc.stderr).strip()


def explain_startup_failure(output: str) -> tuple[str, str]:
    """Extract (missing_library, remediation) from a dynamic-loader error."""
    import re

    match = re.search(r"error while loading shared libraries:\s*([^:\s]+)", output, re.I)
    soname = match.group(1) if match else ""

    if soname:
        package = LIBRARY_PACKAGES.get(soname)
        if package is None:
            # Match by stem so libatomic.so.2 / a future soname bump still resolves.
            stem = soname.split(".so")[0]
            for known, known_package in LIBRARY_PACKAGES.items():
                if known.split(".so")[0] == stem:
                    package = known_package
                    break
        if package:
            return (
                soname,
                f"apt-get install -y --no-install-recommends {package} BEFORE running "
                f"'python -m playwright install' (--with-deps cannot fix its own driver: "
                f"the driver binary is what it execs to compute the package list)",
            )
        return (
            soname,
            f"install the Debian package providing {soname} before running "
            "'python -m playwright install'",
        )

    if "error while loading shared libraries" in output.lower():
        tail = output.strip().splitlines()[-1]
        return ("unknown", f"resolve this loader error before installing browsers: {tail}")
    return ("unknown", "")


def main() -> int:
    try:
        import playwright  # noqa: F401
    except ImportError as exc:
        print(f"PREFLIGHT FAIL: playwright package not installed ({exc})", file=sys.stderr)
        return 2

    node = driver_node_path()
    if node is None:
        print("PREFLIGHT FAIL: Playwright Node driver binary not found", file=sys.stderr)
        return 3

    print(f"driver node: {node}")
    print(f"platform: {platform.machine()} / {platform.system()}")

    missing = missing_shared_libraries()
    if missing:
        packages = " ".join(suggested_packages(missing))
        print(f"PREFLIGHT FAIL: missing shared libraries: {', '.join(missing)}", file=sys.stderr)
        print(f"  fix: apt-get install -y --no-install-recommends {packages}", file=sys.stderr)
        print(
            "  note: this must run BEFORE 'python -m playwright install', because "
            "--with-deps execs this driver to learn its package list",
            file=sys.stderr,
        )
        return 4

    code, output = run_driver(node)
    if code != 0:
        soname, remediation = explain_startup_failure(output)
        print(f"PREFLIGHT FAIL: driver exited {code}: {output.splitlines()[:3]}", file=sys.stderr)
        if soname != "unknown" and remediation:
            print(f"  missing library: {soname}", file=sys.stderr)
            print(f"  fix: {remediation}", file=sys.stderr)
        return 4

    version = output.splitlines()[0] if output else "unknown"
    print(f"PREFLIGHT OK driver node {version}: all shared libraries resolve")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
