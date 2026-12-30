#!/usr/bin/env bash
# Docker-level smoke tests for both advertised scraping modes (P12 hardening).
#
#   ./scripts/docker_scrape_smoke.sh                 # build + verify
#   IMAGE=my-registry/api:tag ./scripts/docker_scrape_smoke.sh
#   SKIP_BUILD=1 ./scripts/docker_scrape_smoke.sh    # verify an already-built image
#
# Deliberately does NOT touch docker-compose.yml: it builds and runs throwaway
# containers so your local compose stack and PostgreSQL volume are untouched.
#
# Checks, in order:
#   1. the image builds (which itself requires the app package to be importable at the
#      self-check layer, plus the driver preflight, browser download and launch check)
#   2. Playwright's Node driver starts inside the container (libatomic et al present)
#   3. Chromium launches AND renders as root with Docker's default 64 MB /dev/shm
#      (precisely the configuration that used to fail)
#   4. Fast Mode (HTTPX) works and does not depend on Playwright at all
#   5. Browser Mode (Playwright) works for search + place pages when egress exists
set -euo pipefail

IMAGE="${IMAGE:-leadpulse-api:smoke}"
SKIP_BUILD="${SKIP_BUILD:-0}"
KEYWORD="${KEYWORD:-dentist mumbai}"
cd "$(dirname "$0")/.."

fail() { echo "SMOKE FAIL: $*" >&2; exit 1; }
step() { echo; echo "=== $* ==="; }

step "1/6 build image $IMAGE"
if [[ "$SKIP_BUILD" != "1" ]]; then
  docker build -t "$IMAGE" . || fail "image build failed (build runs playwright preflight + browser self-check)"
else
  docker image inspect "$IMAGE" >/dev/null 2>&1 || fail "image $IMAGE not found; drop SKIP_BUILD"
  echo "reusing existing image"
fi

step "2/6 Playwright Node driver can start (bootstrap libraries)"
docker run --rm "$IMAGE" python scripts/playwright_preflight.py \
  || fail "playwright driver cannot start; the image is missing libatomic1/libstdc++6"

step "3/6 application package importable from any working directory"
# -w / runs from the filesystem root: catches a missing PYTHONPATH or a self-check layer
# that ran before `COPY app ./app` ("No module named 'app'").
docker run --rm -w / "$IMAGE" python -c \
  'import app.main, app.scraping.browser; print("IMPORT OK", app.__file__)' \
  || fail "app package is not importable in the image (check PYTHONPATH / COPY order)"

step "4/6 Chromium launch + render (root, default 64MB /dev/shm)"
# No --shm-size flag on purpose: prove the container-safe launch args are enough.
docker run --rm --memory=1g "$IMAGE" python scripts/browser_selfcheck.py \
  || fail "chromium did not launch/render inside the container"

step "4b/6 same check with a larger /dev/shm"
docker run --rm --shm-size=1g "$IMAGE" python scripts/browser_selfcheck.py \
  || fail "chromium failed even with --shm-size=1g"

step "5/6 Fast Mode independence from Playwright"
docker run --rm -e PYTHONPATH=/app "$IMAGE" python - <<'PY' || fail "fast mode regressed"
import sys
from importlib.abc import MetaPathFinder

class BlockPlaywright(MetaPathFinder):
    """Simulate an image built without the optional [scraping] extra."""
    def find_spec(self, name, path=None, target=None):
        if name == "playwright" or name.startswith("playwright."):
            raise ImportError(f"blocked for fast-mode isolation test: {name}")
        return None

sys.meta_path.insert(0, BlockPlaywright())

from app.scraping.jobs.search_fast import run_fast_search          # noqa: E402,F401
from app.scraping.jobs.email_extractor import fetch_website_emails  # noqa: E402,F401
from app.scraping.schemas import ScrapeJobSpec                      # noqa: E402,F401
from app.workers.scrape_tasks import execute_scrape_job            # noqa: E402,F401

spec = ScrapeJobSpec(workspace_id="0" * 32, keyword="dentist", fast_mode=True)
assert spec.fast_mode
print("FAST MODE OK: imports and entry points resolve without playwright")
PY

step "6/6 live scrape modes (fast + browser)"
docker run --rm --shm-size=1g "$IMAGE" python scripts/scrape_mode_smoke.py --keyword "$KEYWORD" \
  || fail "scrape mode smoke failed"

echo
echo "SMOKE PASSED: image $IMAGE serves both Fast Mode and Browser Mode."
