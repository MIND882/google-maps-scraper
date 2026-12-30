FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    # Browsers live in a shared, read-only-friendly path so the API process and any
    # Celery worker (root or not) resolve the same Chromium build.
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml ./
# ".[scraping]" installs Playwright: Fast Mode (HTTPX) and Browser Mode (Chromium) are
# both advertised platform features, so the API image must ship the browser runtime.
RUN pip install --upgrade pip && pip install ".[scraping]"

# Chromium + its system libraries, installed by the *same* pinned Playwright package, so
# the browser build always matches the driver it is driven by
# (playwright 1.66.1 -> Chromium r1260 / Chrome for Testing 161.0.8219.4).
# --with-deps pulls the apt packages Chromium needs; the headless shell that
# headless=True launches is included by this target.
RUN python -m playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/* \
    && chmod -R a+rX /ms-playwright

# Fail the build if the browser runtime is not actually usable, instead of shipping an
# image where Browser Mode breaks at runtime with ModuleNotFoundError.
COPY scripts/browser_selfcheck.py ./scripts/browser_selfcheck.py
RUN python ./scripts/browser_selfcheck.py

COPY alembic.ini ./alembic.ini
COPY alembic ./alembic
COPY app ./app
COPY scripts ./scripts

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
