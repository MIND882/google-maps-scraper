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
#   1. the image is buildable and the build-time browser self-check passes
#   2. Chromium launches AND renders as root with Docker's default 64 MB /dev/shm
#      (this is precisely the configuration that used to fail)
#   3. Fast Mode (HTTPX) works and does not depend on Playwright at all
#   4. Browser Mode (Playwright) works for search + place pages when egress exists
set -euo pipefail

IMAGE="${IMAGE:-leadpulse-api:smoke}"
SKIP_BUILD="${SKIP_BUILD:-0}"
KEYWORD="${KEYWORD:-dentist mumbai}"
cd "$(dirname "$0")/.."

fail() { echo "SMOKE FAIL: $*" >&2; exit 1; }
step() { echo; echo "=== $* ==="; }

if [[ "$SKIP_BUILD" != "1" ]]; then
  step "1/4 build image $IMAGE"
  docker build -t "$IMAGE" . || fail "image build failed (includes browser self-check)"
else
  step "1/4 reusing existing image $IMAGE"
  docker image inspect "$IMAGE" >/dev/null 2>&1 || fail "image $IMAGE not found; drop SKIP_BUILD"
fi

step "2/4 Chromium launch + render (root, default 64MB shm)"
# No --shm-size flag on purpose: prove the container-safe launch args are enough.
docker run --rm --memory=1g "$IMAGE" python scripts/browser_selfcheck.py \
  || fail "chromium did not launch/render inside the container"

step "2b/4 confirm same check passes with a larger /dev/shm"
docker run --rm --shm-size=1g "$IMAGE" python scripts/browser_selfcheck.py \
  || fail "chromium failed even with --shm-size=1g"

step "3/4 Fast Mode independence from Playwright"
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

from app.scraping.jobs.search_fast import run_fast_search          # noqa: E402
from app.scraping.jobs.email_extractor import fetch_website_emails  # noqa: E402
from app.scraping.schemas import ScrapeJobSpec                      # noqa: E402
from app.workers.scrape_tasks import execute_scrape_job            # noqa: E402

spec = ScrapeJobSpec(workspace_id="0" * 32, keyword="dentist", fast_mode=True)
assert spec.fast_mode and run_fast_search is not None
print("FAST MODE OK: imports and entry points resolve without playwright")
PY

step "4/4 live scrape modes (fast + browser)"
docker run --rm --shm-size=1g "$IMAGE" python scripts/scrape_mode_smoke.py --keyword "$KEYWORD" \
  || fail "scrape mode smoke failed"

echo
echo "SMOKE PASSED: image $IMAGE serves both Fast Mode and Browser Mode."
