#!/usr/bin/env bash
# Build the Go scraping engine and stage it for the Python image (P15).
#
# The Python platform runs the engine as a subprocess, so the image needs the binary *in its
# build context*: python/docker/engine/google-maps-scraper. This script produces exactly that,
# using whichever toolchain exists — a local Go compiler, or Docker reusing the repository's own
# multi-stage build (root Dockerfile, `builder` target).
#
# The binary is deliberately NOT committed: the repository's .gitignore already excludes
# `google-maps-scraper`. Build it in CI (or locally) before `docker build -f python/Dockerfile`.
#
# Usage:
#   python/scripts/build_go_engine.sh [options]
#
# Options:
#   --go              require the local Go toolchain (default: try local, then Docker)
#   --docker          require Docker; build via `docker build --target builder`
#   --out PATH        output path (default: python/docker/engine/google-maps-scraper)
#   --browsers        also stage Chromium for the engine (needs network; slow)
#   --skip-verify     do not run `binary -version` after building (for cross builds)
#   --check           report what is available and whether the engine is staged; build nothing
#   --clean           remove the staged binary and its provenance file
#   -h, --help        this message
#
# Exit codes: 0 success, 1 usage error, 2 no usable toolchain, 3 build failed, 4 verification
# failed. A missing toolchain is reported as an instruction, never as a silent no-op.

set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PYTHON_DIR="$(dirname -- "${SCRIPT_DIR}")"
REPO_ROOT="$(dirname -- "${PYTHON_DIR}")"
DEFAULT_OUT="${PYTHON_DIR}/docker/engine/google-maps-scraper"

GO_MODULE="github.com/gosom/google-maps-scraper"
PLAYWRIGHT_GO_VERSION="${PLAYWRIGHT_GO_VERSION:-v0.6100.0}"
BUILD_IMAGE="${BUILD_IMAGE:-golang:1.26.5-trixie}"
ENGINE_NAME="google-maps-scraper"

out=""
mode="auto"
verify=1
browsers=0
action="build"

# $1 = message, $2 = exit code. Printing "$*" here would append the exit code to the message,
# which is exactly as confusing in a CI log as it sounds.
die() { printf 'error: %s\n' "${1:-}" >&2; exit "${2:-1}"; }
info() { printf '%s\n' "$*" >&2; }

# --help prints the header comment block, minus the shebang and the blank separator.
usage() { sed -n '2,30p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; }

while [ $# -gt 0 ]; do
  case "$1" in
    --go) mode="go" ;;
    --docker) mode="docker" ;;
    --out) [ $# -ge 2 ] || die "--out needs a path"; out="$2"; shift ;;
    --browsers) browsers=1 ;;
    --skip-verify) verify=0 ;;
    --check) action="check" ;;
    --clean) action="clean" ;;
    -h | --help)
      usage
      exit 0
      ;;
    *) die "unknown option: $1 (see --help)" ;;
  esac
  shift
done

out="${out:-$DEFAULT_OUT}"
stage_dir="$(dirname -- "${out}")"

have() { command -v "$1" >/dev/null 2>&1; }

git_sha() {
  if have git; then
    git -C "${REPO_ROOT}" rev-parse --short HEAD 2>/dev/null || echo "unknown"
  else
    echo "unknown"
  fi
}

provenance() {
  # Recorded next to the binary so an image can be traced back to the exact Go sources it holds.
  local sha
  sha="$(sha256sum "${out}" 2>/dev/null | cut -d' ' -f1 || echo unknown)"
  cat >"${out}.provenance" <<EOF
engine=${ENGINE_NAME}
built_at=$(date -u +%Y-%m-%dT%H:%M:%SZ)
git_sha=$(git_sha)
go_module=${GO_MODULE}
playwright_go=${PLAYWRIGHT_GO_VERSION}
sha256=${sha}
EOF
  info "provenance -> ${out}.provenance"
}

do_clean() {
  rm -f "${out}" "${out}.provenance"
  info "removed ${out}"
  rmdir "${stage_dir}" 2>/dev/null || true
}

do_check() {
  local toolchain="none"
  if have go; then toolchain="go $(go version 2>/dev/null | awk '{print $3}')"; fi
  info "go toolchain:     ${toolchain}"
  info "docker:           $(have docker && docker --version 2>/dev/null || echo 'not available')"
  if [ -x "${out}" ]; then
    info "staged binary:    ${out}"
    "${out}" -version 2>&1 | head -n 1 | sed 's/^/version string:   /' || info "version string:   (binary did not answer)"
  else
    info "staged binary:    MISSING (${out})"
    info "                 SCRAPE_ENGINE=auto/python keeps working; SCRAPE_ENGINE=go will refuse to start."
    info "                 Build it with: $0"
    return 4
  fi
}

build_with_go() {
  info "building with local Go toolchain"
  (
    cd "${REPO_ROOT}"
    CGO_ENABLED=0 go build -trimpath -ldflags "-w -s" -o "${out}" .
  ) || die "go build failed" 3
}

build_with_docker() {
  info "building with Docker (${BUILD_IMAGE} builder stage)"
  # The repository's own Dockerfile already knows how to compile the engine; reuse it instead of
  # duplicating flags here. `--target builder` stops before the runtime stage, which is the one
  # that also downloads browsers.
  local image_tag="gmaps-engine-builder:$(git_sha)"
  docker build --quiet --target builder -t "${image_tag}" -f "${REPO_ROOT}/Dockerfile" "${REPO_ROOT}" \
    >/dev/null || die "docker build failed (is the daemon running?)" 3
  local cid
  cid="$(docker create --entrypoint sh "${image_tag}")" || die "docker create failed" 3
  # `docker cp` follows symlinks and needs no shell in the image.
  docker cp "${cid}:/usr/bin/google-maps-scraper" "${out}" ||
    { docker rm -f "${cid}" >/dev/null 2>&1 || true; die "docker cp failed" 3; }
  docker rm -f "${cid}" >/dev/null 2>&1 || true
  info "copied binary out of ${image_tag}"
}

stage_browsers() {
  # The engine pins playwright-go v0.6100.0 (Chromium 120.0.6099.28), which is a DIFFERENT build
  # from the one the Python Playwright package installs. The two must not share a browsers path,
  # or one driver ends up driving the other's build — that mismatch is a launch failure at runtime
  # and the preflight reports it, so provision the engine its own tree.
  #
  # The repository's root Dockerfile already builds exactly this tree in its `playwright-deps`
  # stage, so extract it from there rather than re-implementing the download.
  have docker || die "--browsers needs docker" 2
  local target="${PYTHON_DIR}/docker/engine/browsers"
  local driver="${PYTHON_DIR}/docker/engine/ms-playwright-go"
  local img="gmaps-engine-browsers:$(git_sha)"
  info "staging Chromium for the engine into ${target} (needs network; several hundred MB)"
  docker build --quiet --target playwright-deps -t "${img}" -f "${REPO_ROOT}/Dockerfile" "${REPO_ROOT}" \
    >/dev/null || die "docker build --target playwright-deps failed" 3
  local cid
  cid="$(docker create --entrypoint sh "${img}")" || die "docker create failed" 3
  mkdir -p "${target}" "${driver}"
  docker cp "${cid}:/opt/browsers/." "${target}" ||
    { docker rm -f "${cid}" >/dev/null 2>&1 || true; die "docker cp browsers failed" 3; }
  docker cp "${cid}:/opt/ms-playwright-go/." "${driver}" ||
    info "note: no /opt/ms-playwright-go in the image; the driver may install its own"
  docker rm -f "${cid}" >/dev/null 2>&1 || true
  docker rmi "${img}" >/dev/null 2>&1 || true
  info "browsers -> ${target}   (set GO_ENGINE_BROWSERS_PATH=${target} in the container env)"
  info "driver   -> ${driver}   (set GO_ENGINE_DRIVER_PATH=${driver})"
}

case "${action}" in
  clean) do_clean; exit 0 ;;
  check) do_check; exit 0 ;;
esac

mkdir -p "${stage_dir}"
[ -w "${stage_dir}" ] || die "${stage_dir} is not writable" 1

built=0
case "${mode}" in
  go)
    have go || die "Go toolchain required (--go) but 'go' is not on PATH; drop --go to build via Docker" 2
    build_with_go
    built=1
    ;;
  docker)
    have docker || die "docker required (--docker) but not on PATH" 2
    build_with_docker
    built=1
    ;;
  auto)
    if have go; then
      build_with_go
      built=1
    elif have docker; then
      build_with_docker
      built=1
    else
      die "no Go toolchain and no Docker on this host.

The engine cannot be built here. Options:
  1. build it on a machine that has Go >= 1.26 (or Docker) and copy the binary to
     ${out}
  2. or run the platform on the Python engine only, which is the default:
     SCRAPE_ENGINE=auto   (uses Go when a binary is present, Python otherwise)
     SCRAPE_ENGINE=python (never touches the Go engine)" 2
    fi
    ;;
esac

[ "${built}" -eq 1 ] || die "nothing was built" 3
chmod 755 "${out}"

if [ "${verify}" -eq 1 ]; then
  version="$("${out}" -version 2>&1 | head -n 1 || true)"
  [ -n "${version}" ] || die "${out} did not answer -version" 4
  info "engine version: ${version}"
fi

provenance
[ "${browsers}" -eq 1 ] && stage_browsers

info "staged -> ${out}"
info "now build the image: docker build -f ${PYTHON_DIR}/Dockerfile ${PYTHON_DIR}"
