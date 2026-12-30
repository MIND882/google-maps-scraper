FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DEBIAN_FRONTEND=noninteractive

# Scripts are invoked as `python ./scripts/<name>.py`, which puts the *script* directory
# on sys.path (not the project root), so `import app` only resolves because PYTHONPATH is
# set explicitly here.
ENV PYTHONPATH=/app

# Browsers live in a shared path so the build-time download and the runtime process
# (API or Celery worker, root or not) resolve the same Chromium build.
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app

# ---------------------------------------------------------------------------
# Bootstrap libraries — MUST precede every Playwright CLI invocation.
#
# Playwright's installer is not Python: it execs the bundled native driver
# (playwright/driver/node), which declares NEEDED libatomic.so.1. Debian's
# python:*-slim images do not ship libatomic, so on a slim base the driver cannot
# start and `--with-deps` fails with:
#     playwright/driver/node: error while loading shared libraries: libatomic.so.1
# That is self-blocking: --with-deps runs the driver to learn its package list, so it
# cannot install the library the driver itself needs. libstdc++6 is pinned alongside
# for the same reason (also a driver NEEDED entry).
# ---------------------------------------------------------------------------
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        libatomic1 \
        libstdc++6 \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml ./
# ".[scraping]" installs Playwright: Fast Mode (HTTPX) and Browser Mode (Chromium) are
# both advertised platform features, so the API image must ship the browser runtime.
RUN pip install --upgrade pip && pip install ".[scraping]"

COPY scripts ./scripts

# Prove the driver can actually start before asking it to install browsers; a build
# failure here points at a missing bootstrap library instead of a confusing loader error.
RUN python ./scripts/playwright_preflight.py

# Chromium + its system libraries, installed by the *same* pinned Playwright package so
# the browser build always matches the driver driving it
# (playwright==1.66.1 -> Chromium r1260 / Chrome for Testing 161.0.8219.4, including the
# chrome-headless-shell artifact that headless=True launches).
# apt lists were removed above, so refresh them in this layer for --with-deps.
RUN apt-get update \
    && python -m playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/* \
    && chmod -R a+rX /ms-playwright

# Application code must be copied BEFORE the self-check: browser_selfcheck.py imports
# app.scraping.browser, the container-safe launch helper it exists to verify. Placing the
# copies here also keeps the heavy browser layer cached (only this cheap layer re-runs
# when app code changes).
COPY alembic.ini ./alembic.ini
COPY alembic ./alembic

# ---------------------------------------------------------------------------
# Optional Go scraping engine (P15).
#
# The platform runs `google-maps-scraper` as a subprocess, so the binary has to live in this
# image. It is NOT committed to git — `python/scripts/build_go_engine.sh` stages it into
# `docker/engine/` before the build, from a Go toolchain or from the repository's own builder
# stage. Copying the *directory* (rather than the file) means the build succeeds whether or not
# the binary was staged: an image without the engine is a valid deployment, because
# SCRAPE_ENGINE=auto falls back to the Python ports.
#
# GO_ENGINE_BINARY is pinned even when absent: a missing binary then produces one clear
# "engine reported unavailable" failure instead of a confusing PATH search at 3am.
# ---------------------------------------------------------------------------
COPY docker/engine /opt/go-engine-in
RUN set -eu; \
    if [ -f /opt/go-engine-in/google-maps-scraper ]; then \
        install -m 0755 /opt/go-engine-in/google-maps-scraper /usr/local/bin/google-maps-scraper; \
        if [ -f /opt/go-engine-in/google-maps-scraper.provenance ]; then \
            install -Dm 0644 /opt/go-engine-in/google-maps-scraper.provenance \
                /usr/local/share/google-maps-scraper/provenance; \
        fi; \
        echo "go engine: staged"; \
    else \
        echo "go engine: not staged — SCRAPE_ENGINE=auto will use the Python engine"; \
    fi; \
    if [ -d /opt/go-engine-in/browsers ]; then \
        mkdir -p /opt/go-engine && cp -a /opt/go-engine-in/browsers /opt/go-engine/browsers; \
        chmod -R a+rX /opt/go-engine; \
        echo "go engine browsers: staged"; \
    else \
        echo "go engine browsers: not staged (run build_go_engine.sh --browsers)"; \
    fi
ENV GO_ENGINE_BINARY=/usr/local/bin/google-maps-scraper \
    DISABLE_TELEMETRY=1
# Reports what the image actually contains without ever failing the build for an absent engine:
# a deployment that does not use the Go engine must still build.
RUN python ./scripts/go_engine_preflight.py --image || true

COPY app ./app

# Fail the build if the browser cannot actually launch and render, so an image where
# Browser Mode is broken can never be produced.
RUN python ./scripts/browser_selfcheck.py

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
