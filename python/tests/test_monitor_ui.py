"""P14 L3 tests: the /monitor page, its data wiring, and its JS behaviour.

Two layers:

* Python asserts the route, the shell reuse, the required regions, and that every endpoint the
  page calls actually exists (so the UI cannot drift away from the API);
* the page's real JavaScript is executed in Node against a DOM stub
  (``tests/support/monitor_ui_harness.js``), so progress rules, feed de-duplication, escaping,
  reconnect and cursor behaviour are verified by running them, not by reading strings.

Nothing here proves a live browser session against a live PostgreSQL job — that is L4.
"""

import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.web.routes import MONITOR_SCRIPT

HARNESS = Path(__file__).resolve().parent / "support" / "monitor_ui_harness.js"


@pytest.fixture(scope="module")
def page() -> tuple[TestClient, str]:
    client = TestClient(create_app())
    resp = client.get("/monitor")
    assert resp.status_code == 200
    return client, resp.text


def _node() -> str:
    node = "/usr/local/bin/node" if Path("/usr/local/bin/node").exists() else "node"
    if not shutil.which(node):
        pytest.skip("node not available")
    return node


def _clean(report: dict, *prefixes: str) -> None:
    """Fail with only the relevant harness assertions, not the whole list."""
    bad = [f for f in report["failures"] if f.startswith(prefixes)]
    assert not bad, bad


def _run_harness() -> dict:
    out = subprocess.run(
        [_node(), str(HARNESS), str(_script_file())],
        capture_output=True, text=True, timeout=120,
    )
    if out.returncode != 0:
        pytest.fail(f"harness failed: {out.stderr.strip()[:800]}")
    return json.loads(out.stdout)


_TMP_DIR = tempfile.mkdtemp(prefix="monitor-ui-")


def _script_file() -> Path:
    """The page script, written to a temp dir so tests leave nothing in the repo."""
    target = Path(_TMP_DIR) / "monitor_script.js"
    target.write_text(MONITOR_SCRIPT, encoding="utf-8")
    return target


# --------------------------------------------------------------------------------------
# Route + shell
# --------------------------------------------------------------------------------------


def test_monitor_route_is_registered(page: tuple) -> None:
    _client, html = page
    assert "<!DOCTYPE html>" in html
    assert "Live Monitor" in html


def test_page_reuses_the_existing_html_shell(page: tuple) -> None:
    """Requirement 3: existing shell, no new frontend framework."""
    _client, html = page
    assert 'class="sidebar"' in html and 'class="topbar"' in html
    assert 'id="ws-select"' in html and 'id="logout-btn"' in html
    assert "initShell()" in html and "apiFetch(" in html
    # No framework, no bundler, no external script.
    assert "react" not in html.lower()
    assert "vue" not in html.lower()
    assert "cdn." not in html.lower()
    assert "<script src=" not in html


def test_monitor_is_in_the_navigation_and_marked_active(page: tuple) -> None:
    _client, html = page
    nav = html.split('<aside class="sidebar"')[1].split("</aside>")[0]
    assert "/monitor" in nav
    assert 'nav-link active" href="/monitor"' in html


@pytest.mark.parametrize(
    "element_id",
    [
        "k-total", "k-running", "k-queued", "k-completed", "k-failed",
        "k-collected", "k-active", "k-qfailed", "k-workers",
        "jobs-body", "workers-body", "feed", "conn-pill", "conn-text", "mon-error",
        # P15 engine panel
        "eng-pill", "eng-pill-text", "eng-state", "eng-detail", "eng-last",
        "eng-runs", "eng-throttled", "eng-fallbacks", "eng-timeouts",
    ],
)
def test_every_required_region_exists(page: tuple, element_id: str) -> None:
    """Requirement 4, checked against the markup the browser receives."""
    _client, html = page
    assert f'id="{element_id}"' in html


def test_engine_panel_ships_empty_and_honest(page: tuple) -> None:
    """No invented engine numbers, and a failure surface that can only come from the API."""
    _client, html = page
    card = html.split('<div class="eng-card">')[1].split(
        '</div>\n\n    <div class="mon-cols">'
    )[0]
    for value in re.findall(r'id="eng-(?:runs|throttled|fallbacks|timeouts)">([^<]*)<', card):
        assert value.strip() in {"", "—"}, value
    assert "checking…" in card, "the panel must not claim an engine before the API answers"
    assert "rate limit" in card.lower() and "fell back" in card.lower()


def test_engine_panel_reads_only_fields_the_api_returns() -> None:
    """Drift guard: the payload keys the script uses must exist on the engine state block."""
    from app.api.v1.monitor import _engine_state
    from app.core.config import get_settings

    declared = set(_engine_state(get_settings()))
    body = re.search(r"function renderEngineState\([\s\S]*?\n    \}", MONITOR_SCRIPT)
    assert body, "renderEngineState must exist"
    read = set(re.findall(r"state\.([a-z_]+)", body.group(0)))
    assert read, "the panel must read the engine state"
    assert read <= declared, f"script reads keys the API never sends: {sorted(read - declared)}"
    # Two-way: the panel must keep telling the operator which engine is selected and whether the
    # binary answered, so renaming those API fields has to break this test.
    assert {"selected", "available", "configured"} <= read, sorted(read)
    assert {"selected", "available", "configured", "version", "error"} <= declared, sorted(declared)


def test_engine_panel_refreshes_on_a_slower_tick(page: tuple) -> None:
    """Run aggregates only change when a scrape finishes; they must not ride the 5s poll."""
    _client, html = page
    assert "/api/v1/monitor/engine" in html
    assert "setInterval(loadEngine" in html
    assert "if (type === \"engine_reported\")" in html, "a finished run repaints the panel at once"


def test_no_demo_values_ship_in_the_markup(page: tuple) -> None:
    """Requirement 6: the server renders placeholders; only the API supplies numbers."""
    _client, html = page
    body = html.split('<div class="mon-grid" id="kpi-grid">')[1].split("</style>")[0]
    values = re.findall(r'id="k-[a-z]+">([^<]*)<', body)
    assert values, "KPI slots should be present"
    assert all(v.strip() in {"", "—"} for v in values), values
    for banned in ("42", "128", "Sample", "lorem", "Demo ", "TODO"):
        assert banned not in body


def test_css_is_well_formed(page: tuple) -> None:
    """Guards the real failure mode: this file is built from f-strings, so {{ leaks as }}."""
    from app.web.routes import MONITOR_CSS

    assert MONITOR_CSS.count("{") == MONITOR_CSS.count("}")
    assert "}}" not in MONITOR_CSS and "{{" not in MONITOR_CSS


def test_every_element_the_script_touches_exists(page: tuple) -> None:
    """A typo in an id would silently blank out part of the dashboard."""
    import re as _re

    from app.web.routes import MONITOR_CONTENT

    declared = set(_re.findall(r'id="([^"]+)"', MONITOR_CONTENT))
    # ids provided by _shell itself
    declared |= {"logout-btn", "user-badge", "ws-select", "toast"}
    used = set(_re.findall(r'getElementById\("([^"]+)"\)', MONITOR_SCRIPT)) | set(
        _re.findall(r'setText\("([^"]+)"', MONITOR_SCRIPT)
    )
    assert used, "the script should drive some elements"
    missing = sorted(used - declared)
    assert not missing, f"script targets elements that are not in the page: {missing}"


def test_page_polls_snapshots_and_streams_events(page: tuple) -> None:
    _client, html = page
    assert "EventSource(" in html
    assert "loadSnapshot" in html
    assert "setInterval(" in html, "snapshot polling keeps the UI correct if SSE is unavailable"


def test_stream_urls_are_relative_not_host_bound(page: tuple) -> None:
    """The preview proxy rewrites hosts; absolute localhost URLs would break there."""
    _client, html = page
    for url in re.findall(r'["\'](/api/v1/monitor[^"\']*)', html):
        assert url.startswith("/api/v1/monitor"), url
    assert "localhost" not in html
    assert "127.0.0.1" not in html


def test_every_endpoint_the_page_calls_exists(page: tuple) -> None:
    """Integration guard: the UI cannot drift away from the API surface."""
    client, _html = page
    schema = client.get("/openapi.json").json()
    declared = set(schema["paths"])
    used = set(re.findall(r'"(/api/v1/monitor[^"?]*)', MONITOR_SCRIPT))
    assert used, "the page must call the monitor API"
    missing = {path for path in used if path not in declared}
    assert not missing, f"page calls unregistered endpoints: {sorted(missing)}"


def test_page_listens_for_the_persisted_event_vocabulary() -> None:
    """The feed must cover every event type L1 emits, not a hand-picked subset."""
    from app.models.monitoring import ALL_EVENT_TYPES

    missing = [t for t in ALL_EVENT_TYPES if f'"{t}"' not in MONITOR_SCRIPT]
    assert not missing, f"events never rendered: {missing}"


def test_feed_and_dom_growth_are_bounded(page: tuple) -> None:
    _client, html = page
    assert "FEED_LIMIT" in html
    assert "removeChild" in html


# --------------------------------------------------------------------------------------
# Behaviour, by executing the page's own JavaScript
# --------------------------------------------------------------------------------------


def test_js_parses_in_the_real_engine() -> None:
    out = subprocess.run(
        [_node(), "--check", str(_script_file())], capture_output=True, text=True, timeout=60
    )
    assert out.returncode == 0, out.stderr[:800]


def test_progress_rules_render_correctly() -> None:
    report = _run_harness()
    assert report["loaded"] is True
    _clean(report, "determinate", "indeterminate", "failed job", "running job", "completed job")


def test_summary_kpis_come_from_the_api_payload() -> None:
    report = _run_harness()
    assert not [f for f in report["failures"] if "KPI" in f], report["failures"]


def test_worker_states_render() -> None:
    report = _run_harness()
    _clean(report, "live worker", "stale worker", "worker shows", "staleness", "empty worker")


def test_activity_feed_is_replay_safe_and_bounded() -> None:
    report = _run_harness()
    assert not [f for f in report["failures"] if f.startswith("feed ")], report["failures"]


def test_user_supplied_text_is_escaped() -> None:
    """Keywords and event messages reach the DOM; they must never become markup."""
    report = _run_harness()
    assert not [f for f in report["failures"] if "esc" in f or "escaped" in f], report["failures"]


def test_connection_and_error_states_render() -> None:
    report = _run_harness()
    assert not [f for f in report["failures"] if f.startswith(("live pill", "reconnecting",
                                                              "offline pill", "error banner"))], (
        report["failures"]
    )


def test_sse_lifecycle_behaves() -> None:
    report = _run_harness()
    stream_failures = [
        f for f in report["failures"]
        if f.startswith(("stream ", "ticket ", "listener ", "ready ", "named event", "done ",
                         "renew ", "onerror", "paused"))
    ]
    assert not stream_failures, stream_failures


def test_harness_reports_no_failures_at_all() -> None:
    """Single source of truth once the individual assertions above have named specifics."""
    report = _run_harness()
    assert report["failures"] == [], report["failures"]
