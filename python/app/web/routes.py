"""Responsive server-rendered customer dashboard (Dashboard, Leads, Raw, Scraping)."""

from html import escape

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

router = APIRouter(tags=["web"])


def _layout(title: str, body: str) -> str:
    safe_title = escape(title)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{safe_title} — Lead Intelligence Platform</title>
  <style>
    body {{ font-family: system-ui, sans-serif; margin: 0; background: #f5f7fa; color: #1f2937; }}
    header {{
      background: #111827; color: #fff; padding: 14px 24px;
      display: flex; gap: 20px; align-items: center; flex-wrap: wrap;
    }}
    header a {{ color: #e5e7eb; text-decoration: none; font-size: 14px; }}
    header a:hover {{ color: #fff; text-decoration: underline; }}
    main {{ max-width: 1120px; margin: 24px auto; padding: 0 16px; }}
    .grid {{
      display: grid; gap: 16px;
      grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
    }}
    .card {{
      background: #fff; border-radius: 8px; padding: 18px;
      box-shadow: 0 1px 3px rgba(0,0,0,.08); margin-bottom: 16px;
    }}
    .muted {{ color: #6b7280; font-size: 13px; }}
    .metric {{ font-size: 28px; font-weight: 700; margin-top: 6px; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 14px; }}
    th, td {{ text-align: left; padding: 10px 8px; border-bottom: 1px solid #e5e7eb; }}
    .note {{
      background: #eff6ff; border: 1px solid #bfdbfe;
      padding: 10px 14px; border-radius: 6px; font-size: 13px;
    }}
  </style>
</head>
<body>
  <header>
    <strong>Lead Intelligence</strong>
    <a href="/dashboard">Dashboard</a>
    <a href="/leads">Qualified Leads</a>
    <a href="/raw">Raw Data</a>
    <a href="/scraping">Scraping Jobs</a>
    <a href="/docs">OpenAPI Docs</a>
  </header>
  <main>{body}</main>
</body>
</html>"""


@router.get("/dashboard", response_class=HTMLResponse)
def dashboard_page() -> HTMLResponse:
    body = """
    <h1>Dashboard</h1>
    <div class="grid">
      <div class="card">
        <div class="muted">Total Businesses</div>
        <div class="metric" id="stat-biz">—</div>
      </div>
      <div class="card">
        <div class="muted">Qualified Leads</div>
        <div class="metric" id="stat-leads">—</div>
      </div>
      <div class="card">
        <div class="muted">Raw Observations</div>
        <div class="metric" id="stat-raw">—</div>
      </div>
      <div class="card">
        <div class="muted">Recent Jobs</div>
        <div class="metric" id="stat-jobs">—</div>
      </div>
    </div>
    <div class="card">
      <h2>API-Backed Workspace View</h2>
      <p class="note">Connect your workspace token or API key via <code>/api/v1/leads</code>,
      <code>/api/v1/raw-observations</code>, and <code>/api/v1/jobs</code>.
      Scores indicate prospect priority only, not creditworthiness.</p>
    </div>
    """
    return HTMLResponse(_layout("Dashboard", body))


@router.get("/leads", response_class=HTMLResponse)
def leads_page() -> HTMLResponse:
    body = """
    <h1>Qualified Leads</h1>
    <div class="card">
      <p class="muted">Use <code>GET /api/v1/leads?workspace_id=...&amp;search=...</code>
      for filtered, sorted, paginated leads and
      <code>GET /api/v1/exports/leads.csv</code> for export.</p>
      <table>
        <thead>
          <tr><th>Business</th><th>Category</th><th>City</th><th>Phone</th><th>Score</th></tr>
        </thead>
        <tbody><tr><td colspan="5" class="muted">No workspace data loaded yet.</td></tr></tbody>
      </table>
    </div>
    """
    return HTMLResponse(_layout("Qualified Leads", body))


@router.get("/raw", response_class=HTMLResponse)
def raw_page() -> HTMLResponse:
    body = """
    <h1>Raw Observations</h1>
    <div class="card">
      <p class="note">Raw observations are immutable. Dashboard views are strictly read-only
      and never alter <code>raw_payload</code>.</p>
      <p class="muted">Backed by <code>GET /api/v1/raw-observations?workspace_id=...</code>.</p>
    </div>
    """
    return HTMLResponse(_layout("Raw Data", body))


@router.get("/scraping", response_class=HTMLResponse)
def scraping_page() -> HTMLResponse:
    body = """
    <h1>Scraping Jobs</h1>
    <div class="card">
      <p class="muted">Submit jobs via <code>POST /api/v1/scrape</code> and track progress via
      <code>GET /api/v1/jobs?workspace_id=...</code>. Jobs run in Celery workers.</p>
    </div>
    """
    return HTMLResponse(_layout("Scraping Jobs", body))
