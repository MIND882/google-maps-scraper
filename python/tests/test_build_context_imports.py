"""Regression test: the build-time self-check must be able to import ``app``.

The Mac Docker build failed at `RUN python ./scripts/browser_selfcheck.py` with
`No module named 'app'` because that layer ran *before* `COPY app ./app`.

These tests emulate the image's import context in a subprocess:

  * the repo is NOT pip-installed into the fake root (mirroring `pip install
    ".[scraping]"` having run while app/ was absent), so the dev venv's PEP 660
    editable finder is removed from ``sys.meta_path``;
  * only the fake image root is on the path, exactly like ``PYTHONPATH=/app``;
  * the self-check is executed with the same ``python ./scripts/<file>`` invocation
    the Dockerfile uses.

That leaves the layer ordering as the single variable under test, which is what the
bug was. (test_dockerfile_browser_support.py asserts the ordering statically.)
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
REPO_PYTHON_DIR = str(ROOT).rstrip("/")

HARNESS = f'''
import os, runpy, sys

root = sys.argv[1]

def owner_module(finder):
    # setuptools installs its editable finder as a CLASS, so the class's own
    # __module__ is what identifies it (type(f).__module__ is just "builtins").
    return str(getattr(finder, "__module__", None) or type(finder).__module__)

sys.meta_path = [f for f in sys.meta_path if "editable" not in owner_module(f).lower()]
sys.path = [p for p in sys.path if p.rstrip("/") != {REPO_PYTHON_DIR!r}]
sys.path.insert(0, root)
os.chdir(root)
sys.argv = ["browser_selfcheck.py"]
assert "app" not in sys.modules
try:
    runpy.run_path(os.path.join(root, "scripts", "browser_selfcheck.py"), run_name="__main__")
except SystemExit as exc:
    print("EXIT_CODE", exc.code)
'''


@pytest.fixture
def harness(tmp_path: Path) -> Path:
    path = tmp_path / "harness.py"
    path.write_text(HARNESS, encoding="utf-8")
    return path


def build_image_root(tmp_path: Path, name: str, *, with_app: bool) -> Path:
    """Materialise what the Dockerfile has copied at the self-check layer."""
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)

    def copy_tree(src: Path, dst: Path) -> None:
        shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))

    copy_tree(ROOT / "scripts", root / "scripts")
    if with_app:
        copy_tree(ROOT / "app", root / "app")
    return root


def run_selfcheck(harness: Path, root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(harness), str(root)],
        capture_output=True,
        text=True,
        timeout=180,
        env={**os.environ, "PYTHONPATH": str(root)},
    )


def test_app_is_unimportable_without_the_copy_and_says_so_clearly(
    tmp_path: Path, harness: Path
) -> None:
    """Reproduces the reported failure, but names the real cause instead of Playwright."""
    root = build_image_root(tmp_path, "layer_without_app", with_app=False)
    result = run_selfcheck(harness, root)

    assert "EXIT_CODE 7" in result.stdout, result.stdout + result.stderr
    combined = result.stdout + result.stderr
    assert "application package not importable" in combined
    assert "No module named 'app'" in combined
    # Actionable, and never blamed on the browser.
    assert "COPY app/" in combined and "PYTHONPATH=/app" in combined
    assert "Playwright session could not start" not in combined


def test_app_becomes_importable_once_the_layer_copies_it(tmp_path: Path, harness: Path) -> None:
    """The fixed ordering: the app import succeeds and the check advances to the browser."""
    root = build_image_root(tmp_path, "layer_with_app", with_app=True)
    result = run_selfcheck(harness, root)
    combined = result.stdout + result.stderr

    assert "application package not importable" not in combined
    assert "No module named 'app'" not in combined
    # Not exit 7: the only remaining failures are genuine browser-stage ones.
    assert "EXIT_CODE 7" not in result.stdout, combined
    assert any(f"EXIT_CODE {code}" in result.stdout for code in (0, 2, 3, 4, 5, 6)), combined


def test_pythonpath_alone_resolves_the_app_package(tmp_path: Path) -> None:
    """Proves ENV PYTHONPATH=/app is sufficient for `import app` from any cwd."""
    root = build_image_root(tmp_path, "layer_for_path_check", with_app=True)
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import app, app.scraping.browser as b;"
            " print(app.__file__); print(b.__file__)",
        ],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=str(tmp_path),  # deliberately NOT the image root
        env={**os.environ, "PYTHONPATH": str(root)},
    )
    assert result.returncode == 0, result.stderr
    # The modules must come from the emulated image root, not the repository checkout.
    for line in result.stdout.splitlines():
        assert line.startswith(str(root)), f"resolved outside the image root: {line}"


def test_preflight_never_depended_on_the_app_package() -> None:
    """The preflight passed in the broken build; confirm that is by design, not luck."""
    source = (ROOT / "scripts" / "playwright_preflight.py").read_text(encoding="utf-8")
    assert "from app." not in source and "import app" not in source
