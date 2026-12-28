# Business Lead Intelligence Platform — Operations & Deployment Runbook

## 1. Local Startup (Docker Compose)

```bash
cd python
cp .env.example .env
# Edit .env with strong credentials for non-local environments
docker compose up --build -d
docker compose exec api alembic upgrade head
```

Health checks:
- `GET http://localhost:8000/health` (liveness)
- `GET http://localhost:8000/health/db` (database readiness)
- `GET http://localhost:8000/docs` (OpenAPI documentation)
- Dashboard views: `/dashboard`, `/leads`, `/raw`, `/scraping`

## 2. Running Celery Workers

```bash
celery -A app.workers.celery_app worker --loglevel=info -Q scraping
```

Playwright browser scraping is optional:
```bash
pip install ".[scraping]"
playwright install chromium
```

## 3. Backup & Recovery (Never Delete Volumes in Production)

```bash
# Logical backup
pg_dump -Fc -U postgres lead_intelligence > lead_intelligence_$(date +%F).dump

# Restore into a target database
pg_restore -d lead_intelligence_restore lead_intelligence_YYYY-MM-DD.dump
```

## 4. Raw Data Retention & Legal Erasure

- By default, `raw_observations` are retained **indefinitely** (`data_retention_policies.retain_days = NULL`).
- The database trigger `trg_raw_observations_immutable_payload` blocks accidental `UPDATE` of `raw_observations.raw_payload`.
- For legally required erasure, follow the workspace-scoped hard-delete or anonymization workflow documented in `docs/business-lead-intelligence-database-architecture.md` §7.

## 5. Production Deployment Requirements

- Replace default signing secret derivation in `app/auth/security.py` with a strong env-injected `SECRET_KEY`.
- Terminate TLS at a reverse proxy (Caddy/Nginx/Cloud LB) and run behind strict CORS/CSRF/rate-limit rules.
- Set `LOG_JSON=true`, `APP_ENV=production`, `APP_DEBUG=false`.
- Run live PostgreSQL 18, Redis, and Celery integration tests before marking any release production-ready.
