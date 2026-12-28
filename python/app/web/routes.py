"""Agency SaaS Dashboard — responsive, API-connected web application.

Palette: Deep Emerald (#065f46 / #059669), Navy (#0f172a / #1e293b), White (#ffffff).
All data is loaded strictly from real /api/v1/* endpoints (no fake records or metrics).
"""

from html import escape

from fastapi import APIRouter
from fastapi.responses import HTMLResponse, RedirectResponse

router = APIRouter(tags=["web"])


def _shell(title: str, active: str, content: str, script: str = "") -> str:
    nav_items = [
        ("dashboard", "/dashboard", "Overview"),
        ("scraping", "/scraping", "Find Businesses"),
        ("jobs", "/jobs", "Scrape Jobs"),
        ("raw", "/raw", "Raw Data"),
        ("leads", "/leads", "Qualified Leads"),
        ("settings", "/settings", "Workspace Settings"),
    ]
    nav_html = "\n".join(
        f'<a class="nav-link {"active" if key == active else ""}" href="{href}">{label}</a>'
        for key, href, label in nav_items
    )
    safe_title = escape(title)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{safe_title} — LeadPulse Agency</title>
  <style>
    :root {{
      --navy: #0f172a;
      --navy-soft: #1e293b;
      --emerald: #065f46;
      --emerald-bright: #059669;
      --emerald-tint: #ecfdf5;
      --bg: #f8fafc;
      --card: #ffffff;
      --border: #e2e8f0;
      --text: #0f172a;
      --muted: #64748b;
      --danger: #b91c1c;
      --warn-bg: #fffbeb;
      --warn-border: #fde68a;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0; font-family: Inter, system-ui, -apple-system, sans-serif;
      background: var(--bg); color: var(--text); display: flex; min-height: 100vh;
    }}
    .sidebar {{
      width: 248px; background: var(--navy); color: #fff; padding: 20px 14px;
      display: flex; flex-direction: column; flex-shrink: 0;
    }}
    .brand {{
      font-weight: 700; font-size: 16px; letter-spacing: -.01em;
      padding: 6px 12px 20px; display: flex; align-items: center; gap: 10px;
    }}
    .brand-dot {{
      width: 10px; height: 10px; border-radius: 999px; background: #10b981;
    }}
    .nav-link {{
      color: #cbd5e1; text-decoration: none; padding: 10px 12px; border-radius: 8px;
      font-size: 14px; font-weight: 500; margin-bottom: 4px; display: block;
    }}
    .nav-link:hover {{ background: var(--navy-soft); color: #fff; }}
    .nav-link.active {{ background: var(--emerald); color: #fff; }}
    .sidebar-footer {{
      margin-top: auto; padding-top: 16px; border-top: 1px solid #334155; font-size: 12px;
    }}
    .main-wrap {{ flex: 1; display: flex; flex-direction: column; min-width: 0; }}
    .topbar {{
      background: var(--card); border-bottom: 1px solid var(--border);
      padding: 12px 24px; display: flex; justify-content: space-between;
      align-items: center; gap: 12px; flex-wrap: wrap;
    }}
    .topbar-left {{ display: flex; align-items: center; gap: 12px; flex-wrap: wrap; }}
    .topbar-right {{ display: flex; align-items: center; gap: 10px; }}
    main {{ padding: 24px; max-width: 1240px; width: 100%; }}
    h1 {{ font-size: 22px; margin: 0 0 6px; }}
    h2 {{ font-size: 16px; margin: 0 0 12px; }}
    .subtitle {{ color: var(--muted); font-size: 14px; margin: 0 0 20px; }}
    .grid-4 {{
      display: grid; gap: 16px; margin-bottom: 20px;
      grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
    }}
    .grid-2 {{
      display: grid; gap: 16px; margin-bottom: 20px;
      grid-template-columns: repeat(auto-fit, minmax(320px, 1fr));
    }}
    .card {{
      background: var(--card); border: 1px solid var(--border); border-radius: 12px;
      padding: 18px; margin-bottom: 16px; box-shadow: 0 1px 2px rgba(15,23,42,.04);
    }}
    .metric-label {{ color: var(--muted); font-size: 12px; font-weight: 600; }}
    .metric-val {{ font-size: 28px; font-weight: 700; margin-top: 6px; color: var(--navy); }}
    .btn {{
      border: 1px solid var(--border); background: #fff; color: var(--text);
      padding: 8px 14px; border-radius: 8px; font-size: 13px; font-weight: 600;
      cursor: pointer; text-decoration: none; display: inline-flex; align-items: center; gap: 6px;
    }}
    .btn-primary {{ background: var(--emerald); color: #fff; border-color: var(--emerald); }}
    .btn-primary:hover {{ background: var(--emerald-bright); }}
    .btn:disabled {{ opacity: .6; cursor: not-allowed; }}
    input, select, textarea {{
      width: 100%; padding: 8px 10px; border: 1px solid var(--border);
      border-radius: 8px; font-size: 14px; background: #fff; color: var(--text);
    }}
    label {{ display: block; font-size: 12px; font-weight: 600; margin-bottom: 4px; }}
    .form-grid {{
      display: grid; gap: 14px;
      grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
    }}
    table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
    th {{
      text-align: left; padding: 10px 8px; color: var(--muted); font-weight: 600;
      border-bottom: 1px solid var(--border); white-space: nowrap;
    }}
    td {{ padding: 10px 8px; border-bottom: 1px solid #f1f5f9; vertical-align: top; }}
    .table-scroll {{ overflow-x: auto; }}
    .badge {{
      display: inline-block; padding: 2px 8px; border-radius: 999px;
      font-size: 11px; font-weight: 600; background: #f1f5f9; color: var(--navy);
    }}
    .badge-ok {{ background: var(--emerald-tint); color: var(--emerald); }}
    .badge-warn {{ background: var(--warn-bg); color: #92400e; }}
    .badge-err {{ background: #fef2f2; color: var(--danger); }}
    .banner-warn {{
      background: var(--warn-bg); border: 1px solid var(--warn-border);
      padding: 12px 14px; border-radius: 8px; font-size: 13px; margin-bottom: 16px;
    }}
    .empty {{ color: var(--muted); font-size: 13px; padding: 20px 8px; text-align: center; }}
    .bar-row {{ display: flex; align-items: center; gap: 10px; margin-bottom: 8px; font-size: 13px; }}
    .bar-track {{ flex: 1; height: 8px; background: #e2e8f0; border-radius: 99px; overflow: hidden; }}
    .bar-fill {{ height: 100%; background: var(--emerald-bright); border-radius: 99px; }}
    #toast {{
      position: fixed; right: 20px; bottom: 20px; padding: 12px 16px; border-radius: 10px;
      background: var(--navy); color: #fff; font-size: 13px; display: none; z-index: 50;
    }}
    pre {{
      background: #0f172a; color: #e2e8f0; padding: 12px; border-radius: 8px;
      overflow-x: auto; font-size: 12px; max-height: 360px;
    }}
    @media (max-width: 820px) {{
      body {{ flex-direction: column; }}
      .sidebar {{ width: 100%; flex-direction: row; flex-wrap: wrap; padding: 10px; gap: 6px; }}
      .brand {{ width: 100%; padding: 4px 8px 8px; }}
      .sidebar-footer {{ display: none; }}
      main {{ padding: 16px; }}
    }}
  </style>
</head>
<body>
  <aside class="sidebar">
    <div class="brand"><span class="brand-dot"></span>LeadPulse Agency</div>
    {nav_html}
    <div class="sidebar-footer">
      <a class="nav-link" href="/docs" target="_blank" rel="noopener">OpenAPI Docs ↗</a>
    </div>
  </aside>
  <div class="main-wrap">
    <header class="topbar">
      <div class="topbar-left">
        <strong style="font-size:14px;">{safe_title}</strong>
        <select id="ws-select" style="width:auto;min-width:190px;padding:6px 8px;font-size:13px;">
          <option value="">Select workspace…</option>
        </select>
      </div>
      <div class="topbar-right">
        <span id="user-badge" style="font-size:13px;color:var(--muted);"></span>
        <button class="btn" id="logout-btn" type="button">Logout</button>
      </div>
    </header>
    <main>{content}</main>
  </div>
  <div id="toast"></div>
  <script>
    const TOKEN_KEY = "lp_access_token";
    const WS_KEY = "lp_workspace_id";

    function toast(msg) {{
      const el = document.getElementById("toast");
      el.textContent = msg;
      el.style.display = "block";
      setTimeout(() => {{ el.style.display = "none"; }}, 3500);
    }}

    function getToken() {{ return localStorage.getItem(TOKEN_KEY) || ""; }}
    function getWorkspaceId() {{ return localStorage.getItem(WS_KEY) || ""; }}

    async function apiFetch(path, opts = {{}}) {{
      const headers = Object.assign({{}}, opts.headers || {{}});
      const token = getToken();
      if (token) headers["Authorization"] = "Bearer " + token;
      if (opts.body && !headers["Content-Type"]) headers["Content-Type"] = "application/json";
      const res = await fetch(path, Object.assign({{}}, opts, {{ headers }}));
      if (res.status === 401) {{
        localStorage.removeItem(TOKEN_KEY);
        window.location.href = "/login";
        throw new Error("Authentication required");
      }}
      if (!res.ok) {{
        let detail = "Request failed (" + res.status + ")";
        try {{
          const data = await res.json();
          if (data.detail) detail = typeof data.detail === "string"
            ? data.detail : JSON.stringify(data.detail);
        }} catch (_) {{}}
        throw new Error(detail);
      }}
      return res;
    }}

    async function initShell() {{
      if (!getToken()) {{ window.location.href = "/login"; return false; }}
      document.getElementById("logout-btn").addEventListener("click", () => {{
        localStorage.removeItem(TOKEN_KEY);
        localStorage.removeItem("lp_refresh_token");
        localStorage.removeItem(WS_KEY);
        window.location.href = "/login";
      }});
      try {{
        const me = await (await apiFetch("/api/v1/auth/me")).json();
        document.getElementById("user-badge").textContent = me.username;
        const workspaces = await (await apiFetch("/api/v1/workspaces")).json();
        const sel = document.getElementById("ws-select");
        sel.innerHTML = "";
        if (!workspaces.length) {{
          sel.innerHTML = '<option value="">No workspace yet</option>';
          return true;
        }}
        let current = getWorkspaceId();
        if (!current || !workspaces.some(w => w.id === current)) {{
          current = workspaces[0].id;
          localStorage.setItem(WS_KEY, current);
        }}
        for (const w of workspaces) {{
          const opt = document.createElement("option");
          opt.value = w.id;
          opt.textContent = w.name;
          if (w.id === current) opt.selected = true;
          sel.appendChild(opt);
        }}
        sel.addEventListener("change", () => {{
          localStorage.setItem(WS_KEY, sel.value);
          window.location.reload();
        }});
      }} catch (err) {{
        toast(err.message);
      }}
      return true;
    }}

    {script}
  </script>
</body>
</html>"""


def _auth_page(mode: str) -> str:
    is_login = mode == "login"
    title = "Sign in" if is_login else "Create account"
    endpoint = "/api/v1/auth/login" if is_login else "/api/v1/auth/register"
    alt_href = "/register" if is_login else "/login"
    alt_text = "Need an agency account? Register" if is_login else "Already registered? Sign in"
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{title} — LeadPulse Agency</title>
  <style>
    body {{
      margin: 0; font-family: Inter, system-ui, sans-serif; min-height: 100vh;
      display: grid; place-items: center; background: #0f172a; color: #0f172a; padding: 16px;
    }}
    .box {{
      width: 100%; max-width: 400px; background: #fff; border-radius: 14px;
      padding: 28px; box-shadow: 0 20px 50px rgba(0,0,0,.3);
    }}
    h1 {{ margin: 0 0 6px; font-size: 22px; }}
    p {{ margin: 0 0 20px; color: #64748b; font-size: 14px; }}
    label {{ display: block; font-size: 12px; font-weight: 600; margin: 12px 0 4px; }}
    input {{
      width: 100%; padding: 10px 12px; border: 1px solid #cbd5e1;
      border-radius: 8px; font-size: 14px; box-sizing: border-box;
    }}
    button {{
      width: 100%; margin-top: 18px; padding: 10px; border: 0; border-radius: 8px;
      background: #065f46; color: #fff; font-weight: 600; font-size: 14px; cursor: pointer;
    }}
    button:hover {{ background: #059669; }}
    .err {{ color: #b91c1c; font-size: 13px; margin-top: 12px; min-height: 18px; }}
    .alt {{ display: block; text-align: center; margin-top: 14px; font-size: 13px; color: #065f46; }}
  </style>
</head>
<body>
  <div class="box">
    <h1>{title}</h1>
    <p>Business Lead Intelligence Platform for agencies &amp; B2B teams.</p>
    <form id="auth-form">
      <label for="username">Username</label>
      <input id="username" required minlength="3" autocomplete="username" />
      <label for="password">Password</label>
      <input id="password" type="password" required minlength="6" autocomplete="current-password" />
      <button type="submit">{title}</button>
      <div class="err" id="err"></div>
    </form>
    <a class="alt" href="{alt_href}">{alt_text}</a>
  </div>
  <script>
    document.getElementById("auth-form").addEventListener("submit", async (e) => {{
      e.preventDefault();
      const errEl = document.getElementById("err");
      errEl.textContent = "";
      const body = JSON.stringify({{
        username: document.getElementById("username").value.trim(),
        password: document.getElementById("password").value,
      }});
      const res = await fetch("{endpoint}", {{
        method: "POST", headers: {{ "Content-Type": "application/json" }}, body
      }});
      const data = await res.json().catch(() => ({{}}));
      if (!res.ok) {{ errEl.textContent = data.detail || "Authentication failed"; return; }}
      localStorage.setItem("lp_access_token", data.access_token);
      localStorage.setItem("lp_refresh_token", data.refresh_token);
      window.location.href = "/dashboard";
    }});
  </script>
</body>
</html>"""


@router.get("/", include_in_schema=False)
def root_redirect() -> RedirectResponse:
    return RedirectResponse(url="/dashboard")


@router.get("/login", response_class=HTMLResponse)
def login_page() -> HTMLResponse:
    return HTMLResponse(_auth_page("login"))


@router.get("/register", response_class=HTMLResponse)
def register_page() -> HTMLResponse:
    return HTMLResponse(_auth_page("register"))


@router.get("/dashboard", response_class=HTMLResponse)
def dashboard_page() -> HTMLResponse:
    content = """
    <h1>Agency Overview</h1>
    <p class="subtitle">Real-time metrics for your active workspace. No placeholder data.</p>
    <div class="grid-4">
      <div class="card"><div class="metric-label">Total Businesses</div>
        <div class="metric-val" id="m-biz">—</div></div>
      <div class="card"><div class="metric-label">Qualified Leads</div>
        <div class="metric-val" id="m-leads">—</div></div>
      <div class="card"><div class="metric-label">High-Priority (≥75)</div>
        <div class="metric-val" id="m-high">—</div></div>
      <div class="card"><div class="metric-label">Raw Observations</div>
        <div class="metric-val" id="m-raw">—</div></div>
    </div>
    <div class="grid-2">
      <div class="card"><h2>Industry / Category Distribution</h2><div id="dist-cat" class="empty">Loading…</div></div>
      <div class="card"><h2>Location Distribution</h2><div id="dist-city" class="empty">Loading…</div></div>
    </div>
    <div class="card">
      <h2>Recent Scraping Jobs</h2>
      <div class="table-scroll">
        <table><thead><tr><th>Keyword</th><th>Status</th><th>Results</th></tr></thead>
        <tbody id="recent-jobs"><tr><td colspan="3" class="empty">Loading…</td></tr></tbody></table>
      </div>
    </div>
    """
    script = """
    function renderBars(id, counts) {
      const el = document.getElementById(id);
      const entries = Object.entries(counts).sort((a,b) => b[1]-a[1]).slice(0, 6);
      if (!entries.length) { el.innerHTML = '<div class="empty">No data collected yet.</div>'; return; }
      const max = entries[0][1];
      el.innerHTML = entries.map(([k,v]) =>
        `<div class="bar-row"><span style="width:130px;overflow:hidden;text-overflow:ellipsis;">${k}</span>
         <div class="bar-track"><div class="bar-fill" style="width:${Math.round(v/max*100)}%"></div></div>
         <strong>${v}</strong></div>`
      ).join("");
    }
    (async () => {
      if (!await initShell()) return;
      const ws = getWorkspaceId();
      if (!ws) {
        document.getElementById("dist-cat").textContent = "Create a workspace in Settings to begin.";
        document.getElementById("dist-city").textContent = "";
        return;
      }
      try {
        const [leads, raw, jobs] = await Promise.all([
          apiFetch("/api/v1/leads?workspace_id=" + ws + "&limit=200").then(r => r.json()),
          apiFetch("/api/v1/raw-observations?workspace_id=" + ws + "&limit=200").then(r => r.json()),
          apiFetch("/api/v1/jobs?workspace_id=" + ws + "&limit=10").then(r => r.json()),
        ]);
        document.getElementById("m-biz").textContent = leads.length;
        document.getElementById("m-leads").textContent = leads.filter(l => l.phone_normalized || l.website_normalized).length;
        document.getElementById("m-high").textContent = leads.filter(l => (l.score || 0) >= 75).length;
        document.getElementById("m-raw").textContent = raw.length;
        const cats = {}, cities = {};
        for (const l of leads) {
          if (l.primary_category) cats[l.primary_category] = (cats[l.primary_category] || 0) + 1;
          if (l.city) cities[l.city] = (cities[l.city] || 0) + 1;
        }
        renderBars("dist-cat", cats);
        renderBars("dist-city", cities);
        const tb = document.getElementById("recent-jobs");
        tb.innerHTML = jobs.length
          ? jobs.map(j => `<tr><td>${j.keyword}</td><td><span class="badge">${j.status}</span></td><td>${j.result_count}</td></tr>`).join("")
          : '<tr><td colspan="3" class="empty">No scrape jobs yet. Start one in Find Businesses.</td></tr>';
      } catch (err) { toast(err.message); }
    })();
    """
    return HTMLResponse(_shell("Overview Dashboard", "dashboard", content, script))


@router.get("/scraping", response_class=HTMLResponse)
def scraping_page() -> HTMLResponse:
    content = """
    <h1>Find Businesses</h1>
    <p class="subtitle">Launch a responsible Google Maps collection job for your active workspace.</p>
    <div class="banner-warn">
      <strong>Responsible Data Collection:</strong> Respect applicable source terms, rate limits,
      and privacy laws. Only publicly displayed business information is collected.
    </div>
    <div class="card">
      <form id="scrape-form">
        <div class="form-grid">
          <div><label>Search Keyword *</label><input id="keyword" required placeholder="e.g. Digital marketing agencies in Mumbai" /></div>
          <div><label>Language</label><input id="lang" value="en" maxlength="5" /></div>
          <div><label>Max Depth</label><input id="max_depth" type="number" min="1" max="50" value="1" /></div>
          <div><label>Zoom</label><input id="zoom" type="number" min="1" max="21" value="15" /></div>
          <div><label>Latitude (optional)</label><input id="lat" type="number" step="any" placeholder="19.0760" /></div>
          <div><label>Longitude (optional)</label><input id="lon" type="number" step="any" placeholder="72.8777" /></div>
          <div><label>Radius (meters, optional)</label><input id="radius" type="number" min="100" placeholder="5000" /></div>
          <div><label>Mode</label>
            <select id="fast_mode"><option value="true">Fast Mode (HTTPX)</option><option value="false">Browser Mode (Playwright)</option></select>
          </div>
        </div>
        <div style="margin-top:14px;display:flex;align-items:center;gap:8px;">
          <input id="extract_email" type="checkbox" style="width:auto;" />
          <label for="extract_email" style="margin:0;font-weight:500;">Extract publicly listed website emails (optional)</label>
        </div>
        <div style="margin-top:18px;">
          <button class="btn btn-primary" id="submit-btn" type="submit">Start Scraping Job</button>
        </div>
      </form>
    </div>
    """
    script = """
    (async () => {
      if (!await initShell()) return;
      document.getElementById("scrape-form").addEventListener("submit", async (e) => {
        e.preventDefault();
        const ws = getWorkspaceId();
        if (!ws) { toast("Create or select a workspace first."); return; }
        const btn = document.getElementById("submit-btn");
        btn.disabled = true;
        try {
          const payload = {
            workspace_id: ws,
            keyword: document.getElementById("keyword").value.trim(),
            lang: document.getElementById("lang").value.trim() || "en",
            max_depth: parseInt(document.getElementById("max_depth").value, 10) || 1,
            zoom: parseInt(document.getElementById("zoom").value, 10) || 15,
            fast_mode: document.getElementById("fast_mode").value === "true",
            extract_email: document.getElementById("extract_email").checked,
          };
          const lat = document.getElementById("lat").value;
          const lon = document.getElementById("lon").value;
          const rad = document.getElementById("radius").value;
          if (lat) payload.lat = parseFloat(lat);
          if (lon) payload.lon = parseFloat(lon);
          if (rad) payload.radius_meters = parseFloat(rad);
          await apiFetch("/api/v1/scrape", { method: "POST", body: JSON.stringify(payload) });
          toast("Scrape job queued!");
          setTimeout(() => { window.location.href = "/jobs"; }, 600);
        } catch (err) {
          toast(err.message);
          btn.disabled = false;
        }
      });
    })();
    """
    return HTMLResponse(_shell("Find Businesses", "scraping", content, script))


@router.get("/jobs", response_class=HTMLResponse)
def jobs_page() -> HTMLResponse:
    content = """
    <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;margin-bottom:12px;">
      <div><h1>Scrape Jobs</h1><p class="subtitle" style="margin:0;">Live Celery job statuses and result counts.</p></div>
      <div style="display:flex;gap:8px;">
        <button class="btn" id="refresh-btn">Refresh</button>
        <a class="btn btn-primary" href="/scraping">+ New Scrape</a>
      </div>
    </div>
    <div class="card table-scroll">
      <table>
        <thead><tr><th>Job ID</th><th>Keyword</th><th>Status</th><th>Results</th><th>Celery Task</th></tr></thead>
        <tbody id="jobs-body"><tr><td colspan="5" class="empty">Loading…</td></tr></tbody>
      </table>
    </div>
    """
    script = """
    async function loadJobs() {
      const ws = getWorkspaceId();
      if (!ws) return;
      const jobs = await (await apiFetch("/api/v1/jobs?workspace_id=" + ws + "&limit=100")).json();
      const tb = document.getElementById("jobs-body");
      tb.innerHTML = jobs.length
        ? jobs.map(j => {
            const cls = j.status === "completed" ? "badge-ok" : (j.status === "failed" ? "badge-err" : "badge-warn");
            return `<tr><td style="font-family:monospace;font-size:12px;">${j.id.slice(0,8)}…</td>
              <td>${j.keyword}</td><td><span class="badge ${cls}">${j.status}</span></td>
              <td>${j.result_count}</td><td style="font-family:monospace;font-size:11px;">${j.celery_task_id || "—"}</td></tr>`;
          }).join("")
        : '<tr><td colspan="5" class="empty">No jobs yet.</td></tr>';
    }
    (async () => {
      if (!await initShell()) return;
      document.getElementById("refresh-btn").addEventListener("click", () => loadJobs().catch(e => toast(e.message)));
      await loadJobs().catch(e => toast(e.message));
    })();
    """
    return HTMLResponse(_shell("Scrape Jobs", "jobs", content, script))


@router.get("/raw", response_class=HTMLResponse)
def raw_page() -> HTMLResponse:
    content = """
    <h1>Raw Data</h1>
    <p class="subtitle">Immutable original observations preserved verbatim with source metadata.</p>
    <div class="card table-scroll">
      <table>
        <thead><tr><th>Observation ID</th><th>Business</th><th>Query</th><th>Source</th><th>Status</th><th>Payload</th></tr></thead>
        <tbody id="raw-body"><tr><td colspan="6" class="empty">Loading…</td></tr></tbody>
      </table>
    </div>
    <div class="card" id="payload-card" style="display:none;">
      <h2>Original Immutable Payload</h2>
      <pre id="payload-pre"></pre>
    </div>
    """
    script = """
    let rawRows = [];
    window.showRaw = (idx) => {
      document.getElementById("payload-card").style.display = "block";
      document.getElementById("payload-pre").textContent = JSON.stringify(rawRows[idx].raw_payload, null, 2);
    };
    (async () => {
      if (!await initShell()) return;
      const ws = getWorkspaceId();
      if (!ws) return;
      rawRows = await (await apiFetch("/api/v1/raw-observations?workspace_id=" + ws + "&limit=100")).json();
      const tb = document.getElementById("raw-body");
      tb.innerHTML = rawRows.length
        ? rawRows.map((r,i) => `<tr>
            <td style="font-family:monospace;font-size:12px;">${r.id.slice(0,8)}…</td>
            <td>${r.raw_payload.title || "—"}</td>
            <td>${r.search_query || "—"}</td>
            <td>${r.source}</td>
            <td><span class="badge">${r.ingestion_status}</span></td>
            <td><button class="btn" onclick="showRaw(${i})">View JSON</button></td>
          </tr>`).join("")
        : '<tr><td colspan="6" class="empty">No raw observations collected yet.</td></tr>';
    })();
    """
    return HTMLResponse(_shell("Raw Data", "raw", content, script))


@router.get("/leads", response_class=HTMLResponse)
def leads_page() -> HTMLResponse:
    content = """
    <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;margin-bottom:12px;">
      <div><h1>Qualified Leads</h1><p class="subtitle" style="margin:0;">Prioritized prospects with score-based filtering and CSV export.</p></div>
      <button class="btn btn-primary" id="export-btn">Export CSV</button>
    </div>
    <div class="card">
      <div class="form-grid">
        <div><label>Search</label><input id="f-search" placeholder="Business name…" /></div>
        <div><label>City</label><input id="f-city" placeholder="e.g. Mumbai" /></div>
        <div><label>Category</label><input id="f-cat" placeholder="e.g. Loan agency" /></div>
        <div><label>Min Score</label><input id="f-score" type="number" min="0" max="100" placeholder="0" /></div>
      </div>
      <div style="margin-top:12px;">
        <button class="btn" id="apply-btn">Apply Filters</button>
      </div>
    </div>
    <div class="card table-scroll">
      <table>
        <thead><tr><th>Business</th><th>Category</th><th>City</th><th>Phone</th><th>Website</th><th>Score</th><th></th></tr></thead>
        <tbody id="leads-body"><tr><td colspan="7" class="empty">Loading…</td></tr></tbody>
      </table>
    </div>
    """
    script = """
    async function loadLeads() {
      const ws = getWorkspaceId();
      if (!ws) return;
      const params = new URLSearchParams({ workspace_id: ws, limit: "100" });
      const s = document.getElementById("f-search").value.trim();
      const c = document.getElementById("f-city").value.trim();
      const cat = document.getElementById("f-cat").value.trim();
      const ms = document.getElementById("f-score").value.trim();
      if (s) params.set("search", s);
      if (c) params.set("city", c);
      if (cat) params.set("category", cat);
      if (ms) params.set("min_score", ms);
      const rows = await (await apiFetch("/api/v1/leads?" + params)).json();
      const tb = document.getElementById("leads-body");
      tb.innerHTML = rows.length
        ? rows.map(l => `<tr>
            <td><strong>${l.canonical_name}</strong></td>
            <td>${l.primary_category || "—"}</td>
            <td>${l.city || "—"}</td>
            <td>${l.phone_normalized || "—"}</td>
            <td>${l.website_normalized ? `<a href="${l.website_normalized}" target="_blank" rel="noopener">Visit</a>` : "—"}</td>
            <td>${l.score !== null ? `<span class="badge badge-ok">${l.score} (${l.grade})</span>` : '<span class="badge">Unscored</span>'}</td>
            <td><a class="btn" href="/businesses/${l.id}">Detail</a></td>
          </tr>`).join("")
        : '<tr><td colspan="7" class="empty">No matching leads found.</td></tr>';
    }
    (async () => {
      if (!await initShell()) return;
      document.getElementById("apply-btn").addEventListener("click", () => loadLeads().catch(e => toast(e.message)));
      document.getElementById("export-btn").addEventListener("click", async () => {
        const ws = getWorkspaceId();
        if (!ws) return;
        const res = await apiFetch("/api/v1/exports/leads.csv?workspace_id=" + ws);
        const blob = await res.blob();
        const a = document.createElement("a");
        a.href = URL.createObjectURL(blob);
        a.download = "leads.csv";
        a.click();
      });
      await loadLeads().catch(e => toast(e.message));
    })();
    """
    return HTMLResponse(_shell("Qualified Leads", "leads", content, script))


@router.get("/businesses/{business_id}", response_class=HTMLResponse)
def business_detail_page(business_id: str) -> HTMLResponse:
    safe_id = escape(business_id)
    content = """
    <a class="btn" href="/leads" style="margin-bottom:14px;">← Back to Qualified Leads</a>
    <div id="detail-root" class="card"><div class="empty">Loading lead detail…</div></div>
    """
    script = f"""
    (async () => {{
      if (!await initShell()) return;
      const ws = getWorkspaceId();
      if (!ws) return;
      try {{
        const d = await (await apiFetch("/api/v1/leads/{safe_id}?workspace_id=" + ws)).json();
        const root = document.getElementById("detail-root");
        const scoreHtml = d.score
          ? `<span class="badge badge-ok" style="font-size:14px;">Score: ${{d.score.score}} (${{d.score.grade}})</span>
             <pre>${{JSON.stringify(d.score.factors, null, 2)}}</pre>`
          : '<div class="empty">Not scored yet.</div>';
        root.innerHTML = `
          <h1>${{d.canonical_name}}</h1>
          <p class="subtitle">${{d.primary_category || "Uncategorized"}} · ${{d.city || "Location unknown"}}</p>
          <div class="grid-2">
            <div class="card"><h2>Contacts</h2>
              <p><strong>Phone:</strong> ${{d.phone_normalized || "—"}}</p>
              <p><strong>Website:</strong> ${{d.website_normalized || "—"}}</p>
            </div>
            <div class="card"><h2>Lead Score Explanation</h2>${{scoreHtml}}</div>
          </div>
          <div class="card"><h2>Enrichment History</h2>
            <pre>${{JSON.stringify(d.enrichment_records, null, 2)}}</pre>
          </div>
          <div class="card"><h2>Field-Level Provenance</h2>
            <pre>${{JSON.stringify(d.provenance, null, 2)}}</pre>
          </div>`;
      }} catch (err) {{
        document.getElementById("detail-root").innerHTML = `<div class="empty">${{err.message}}</div>`;
      }}
    }})();
    """
    return HTMLResponse(_shell("Lead Detail", "leads", content, script))


@router.get("/settings", response_class=HTMLResponse)
def settings_page() -> HTMLResponse:
    content = """
    <h1>Workspace &amp; Agency Settings</h1>
    <p class="subtitle">Manage multi-tenant workspaces and team members.</p>
    <div class="grid-2">
      <div class="card">
        <h2>Create Workspace</h2>
        <form id="ws-form">
          <label>Workspace Name</label>
          <input id="ws-name" required minlength="2" placeholder="Acme Digital Agency" />
          <label style="margin-top:10px;">Slug (lowercase, hyphens)</label>
          <input id="ws-slug" required pattern="^[a-z0-9-]+$" placeholder="acme-digital" />
          <button class="btn btn-primary" style="margin-top:14px;" type="submit">Create Workspace</button>
        </form>
      </div>
      <div class="card">
        <h2>Active Workspace Members</h2>
        <div id="members-list" class="empty">Loading…</div>
      </div>
    </div>
    """
    script = """
    (async () => {
      if (!await initShell()) return;
      document.getElementById("ws-form").addEventListener("submit", async (e) => {
        e.preventDefault();
        try {
          const ws = await (await apiFetch("/api/v1/workspaces", {
            method: "POST",
            body: JSON.stringify({
              name: document.getElementById("ws-name").value.trim(),
              slug: document.getElementById("ws-slug").value.trim(),
            }),
          })).json();
          localStorage.setItem(WS_KEY, ws.id);
          toast("Workspace created!");
          setTimeout(() => window.location.reload(), 500);
        } catch (err) { toast(err.message); }
      });
      const ws = getWorkspaceId();
      if (!ws) return;
      try {
        const members = await (await apiFetch("/api/v1/workspaces/" + ws + "/members")).json();
        document.getElementById("members-list").innerHTML = members.length
          ? members.map(m => `<div style="padding:6px 0;border-bottom:1px solid #f1f5f9;">User #${m.user_id} <span class="badge">${m.role}</span></div>`).join("")
          : '<div class="empty">No members found.</div>';
      } catch (err) { toast(err.message); }
    })();
    """
    return HTMLResponse(_shell("Workspace Settings", "settings", content, script))
