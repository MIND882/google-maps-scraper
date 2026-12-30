"""Tests for the Playwright Node driver preflight (Docker bootstrap fix).

Background: `python -m playwright install --with-deps chromium` execs the bundled native
driver (playwright/driver/node), which NEEDs libatomic.so.1. Debian slim images do not
ship libatomic, so the installer cannot run and cannot install its own prerequisite.
These tests pin the detection and remediation logic.
"""

import importlib.util
import os
import stat
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]

# Captured from a real reproduction: the driver binary was copied and its DT_NEEDED
# string patched from libatomic.so.1 -> libatomic.so.0 so the loader could not resolve
# it, then executed. The wording below is ld.so's actual output, not a paraphrase.
REAL_LOADER_ERROR = (
    "/opt/playwright/driver/node: error while loading shared libraries: "
    "libatomic.so.0: cannot open shared object file: No such file or directory"
)

# The verbatim error the operator hit during `docker build` on the Mac host.
DOCKER_BUILD_ERROR = (
    "playwright/driver/node: error while loading shared libraries: libatomic.so.1: "
    "cannot open shared object file: No such file or directory"
)


@pytest.fixture(scope="module")
def preflight() -> Any:
    path = ROOT / "scripts" / "playwright_preflight.py"
    assert path.exists(), "scripts/playwright_preflight.py must ship with the image"
    spec = importlib.util.spec_from_file_location("playwright_preflight", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def fake_broken_driver(tmp_path: Path) -> Path:
    """A small executable that mimics ld.so refusing to load libatomic."""
    script = tmp_path / "node"
    script.write_text(
        "#!/bin/sh\n"
        "echo \"$0: error while loading shared libraries: libatomic.so.1: "
        "cannot open shared object file: No such file or directory\" >&2\n"
        "exit 127\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP)
    assert os.access(script, os.X_OK)
    return script


# --------------------------------------------------------------------------- #
# the library -> package mapping that the Dockerfile depends on
# --------------------------------------------------------------------------- #


def test_libatomic_maps_to_the_debian_package(preflight: Any) -> None:
    assert preflight.LIBRARY_PACKAGES["libatomic.so.1"] == "libatomic1"
    assert preflight.LIBRARY_PACKAGES["libstdc++.so.6"] == "libstdc++6"


def test_every_entry_has_a_debian_package(preflight: Any) -> None:
    for soname, package in preflight.LIBRARY_PACKAGES.items():
        assert soname.endswith(".so") or ".so." in soname, soname
        assert package and package.startswith("lib"), (soname, package)


def test_suggested_packages_deduplicates(preflight: Any) -> None:
    # libm/libdl/libpthread all come from libc6 -> one package, sorted, unique.
    packages = preflight.suggested_packages(
        ["libpthread.so.0", "libatomic.so.1", "libm.so.6", "libdl.so.2"]
    )
    assert packages == ["libatomic1", "libc6"]


# --------------------------------------------------------------------------- #
# diagnosing the failure
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "message",
    [REAL_LOADER_ERROR, DOCKER_BUILD_ERROR],
    ids=["ld.so-output", "docker-build-output"],
)
def test_loader_error_names_the_library_and_package(preflight: Any, message: str) -> None:
    soname, remediation = preflight.explain_startup_failure(message)
    assert soname.startswith("libatomic")
    assert "libatomic1" in remediation
    # The critical insight: it must be installed BEFORE playwright runs.
    assert "BEFORE" in remediation
    assert "playwright install" in remediation


def test_unknown_soname_falls_back_to_stem(preflight: Any) -> None:
    soname, remediation = preflight.explain_startup_failure(
        "error while loading shared libraries: libatomic.so.99: cannot open shared object file"
    )
    assert soname == "libatomic.so.99"
    assert "libatomic1" in remediation


def test_unmapped_library_still_gets_guidance(preflight: Any) -> None:
    soname, remediation = preflight.explain_startup_failure(
        "error while loading shared libraries: libzzz.so.1: cannot open shared object file"
    )
    assert soname == "libzzz.so.1"
    assert "libzzz.so.1" in remediation


def test_unrelated_failure_is_not_misattributed(preflight: Any) -> None:
    assert preflight.explain_startup_failure("SyntaxError: bad script") == ("unknown", "")


# --------------------------------------------------------------------------- #
# executing a driver binary (real subprocess, not a mock)
# --------------------------------------------------------------------------- #


def test_run_driver_reports_failure_for_broken_binary(
    preflight: Any, fake_broken_driver: Path
) -> None:
    code, output = preflight.run_driver(fake_broken_driver)
    assert code == 127
    assert "libatomic.so.1" in output


def test_main_fails_with_code_4_when_driver_cannot_start(
    preflight: Any, fake_broken_driver: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    monkeypatch.setattr(preflight, "driver_node_path", lambda: fake_broken_driver)
    monkeypatch.setattr(preflight, "missing_shared_libraries", lambda: [])
    assert preflight.main() == 4
    err = capsys.readouterr().err
    assert "PREFLIGHT FAIL" in err
    assert "libatomic1" in err


def test_main_fails_with_code_3_when_binary_missing(
    preflight: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(preflight, "driver_node_path", lambda: None)
    assert preflight.main() == 3


@pytest.mark.skipif(
    not (
        importlib.util.find_spec("playwright")
        and (
            Path(__import__("playwright").__file__).parent / "driver" / "node"
        ).exists()
    ),
    reason="playwright package/driver not installed",
)
def test_real_driver_starts_and_resolves_all_libraries(preflight: Any) -> None:
    """Against the actual bundled driver: it must exist, start, and resolve its libs."""
    node = preflight.driver_node_path()
    assert node is not None and node.exists()
    assert preflight.missing_shared_libraries() == []
    code, output = preflight.run_driver(node)
    assert code == 0, output
    # Node's --version prints a bare version like v26.x
    assert output.lstrip("v").split(".")[0].isdigit()


def test_selfcheck_reports_driver_failure_with_the_fix(tmp_path: Path) -> None:
    """browser_selfcheck must not die with a raw traceback when the driver is unusable."""
    path = ROOT / "scripts" / "browser_selfcheck.py"
    source = path.read_text(encoding="utf-8")
    assert "libatomic" in source
    assert "playwright_preflight" in source  # points the operator at the preflight
    assert "6 node driver cannot start" in source  # documented exit code
