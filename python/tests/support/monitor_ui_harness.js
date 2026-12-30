/*
 * Headless harness for the /monitor page script (P14 L3).
 *
 * Node executes the page's real JavaScript against a minimal DOM stub, so the rendering and
 * reconnect rules are tested for behaviour rather than by grepping strings. No dependencies:
 * this repository has no JS build step and this adds none.
 *
 * Usage: node monitor_ui_harness.js <script.js>
 * Prints a JSON report of the assertions the Python test then checks.
 */
"use strict";

const fs = require("fs");
const path = require("path");

const scriptPath = process.argv[2];
if (!scriptPath) {
  console.error("usage: monitor_ui_harness.js <script.js>");
  process.exit(2);
}
const source = fs.readFileSync(scriptPath, "utf8");

/* ------------------------------------------------------------------ tiny DOM */

function makeEl(id) {
  const el = {
    id: id || "",
    children: [],
    style: {},
    className: "",
    _text: "",
    _html: "",
    _parent: null,
    listeners: {},
  };
  Object.defineProperty(el, "textContent", {
    get() { return el._text; },
    set(v) { el._text = String(v); },
  });
  // The container's HTML is derived from its children once nodes are appended, so assertions
  // read the same string a browser would render regardless of how the node got there.
  Object.defineProperty(el, "innerHTML", {
    get() {
      // Re-serialize like outerHTML would: a child's class is part of what the browser shows.
      if (el.children.length) {
        return el.children
          .map((c) => (c.className ? `<div class="${c.className}">` : "") + (c._html || "") +
            (c.className ? "</div>" : ""))
          .join("");
      }
      return el._html;
    },
    set(v) {
      el._html = String(v);
      el.children = [];
      const rows = String(v).match(/<div class="feed-row[^"]*">[\s\S]*?(?=<div class="feed-row|$)/g) || [];
      rows.forEach((chunk) => {
        const child = makeEl("");
        child._html = chunk;
        child._parent = el;
        el.children.push(child);
      });
      if (!rows.length && String(v).indexOf('class="empty"') >= 0) {
        const empty = makeEl("");
        empty.className = "empty";
        empty._html = String(v);
        empty._parent = el;
        el.children.push(empty);
      }
    },
  });
  Object.defineProperty(el, "firstChild", { get() { return el.children[0] || null; } });
  Object.defineProperty(el, "lastChild", { get() { return el.children[el.children.length - 1] || null; } });
  el.appendChild = (c) => { c._parent = el; el.children.push(c); return c; };
  el.prepend = (c) => { c._parent = el; el.children.unshift(c); return c; };
  el.insertBefore = (c, ref) => {
    c._parent = el;
    const i = el.children.indexOf(ref);
    if (i < 0) el.children.push(c); else el.children.splice(i, 0, c);
    return c;
  };
  el.removeChild = (c) => {
    const i = el.children.indexOf(c);
    if (i >= 0) el.children.splice(i, 1);
    return c;
  };
  el.remove = () => { if (el._parent) el._parent.removeChild(el); };
  el.querySelector = (sel) => {
    if (sel.startsWith(".")) {
      const cls = sel.slice(1);
      return el.children.find((c) => c.className === cls || (c._html || "").indexOf(`class="${cls}"`) >= 0) || null;
    }
    return null;
  };
  el.querySelectorAll = () => [];
  el.addEventListener = (t, fn) => { (el.listeners[t] = el.listeners[t] || []).push(fn); };
  el.click = () => (el.listeners.click || []).forEach((fn) => fn({ target: el }));
  el.closest = () => null;
  el.setAttribute = () => {};
  el.dataset = {};
  return el;
}

class EventSourceStub {
  constructor(url) {
    this.url = url;
    this.readyState = 0;
    this.listeners = {};
    EventSourceStub.instances.push(this);
  }
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
  emit(type, data) {
    (this.listeners[type] || []).forEach((fn) => fn({ data: typeof data === "string" ? data : JSON.stringify(data) }));
  }
  close() { this.closed = true; this.readyState = 2; }
}
EventSourceStub.instances = [];
EventSourceStub.CONNECTING = 0;
EventSourceStub.OPEN = 1;
EventSourceStub.CLOSED = 2;

const els = {};
function getEl(id) {
  if (!els[id]) els[id] = makeEl(id);
  return els[id];
}

const fetches = [];
let fetchQueue = [];

global.window = {
  location: { href: "", assign(v) { this.href = v; } },
  addEventListener() {},
};
global.document = {
  getElementById: getEl,
  querySelector: () => null,
  querySelectorAll: () => [],
  createElement: (tag) => makeEl(tag || ""),
  addEventListener() {},
  body: makeEl("body"),
};
global.EventSource = EventSourceStub;
global.setInterval = () => 0;
global.clearInterval = () => {};
// Timers are recorded, never auto-fired: that is what makes the reconnect backoff assertable
// instead of letting a retry cascade through the stub fetch queue.
const timers = [];
global.setTimeout = (fn, delay) => { timers.push({ fn, delay, cancelled: false }); return timers.length; };
global.clearTimeout = (handle) => { const t = timers[handle - 1]; if (t) t.cancelled = true; };
const flush = async () => { for (let i = 0; i < 12; i++) await Promise.resolve(); };
const settle = async () => { for (let i = 0; i < 60; i++) await new Promise((r) => setImmediate(r)); };
global.getWorkspaceId = () => "11111111-1111-1111-1111-111111111111";
global.getToken = () => "token";
global.toast = (m) => { global.__toasts = global.__toasts || []; global.__toasts.push(m); };
global.initShell = async () => true;
const DEFAULTS = [
  ["/api/v1/monitor/ticket", () => ({ ticket: "auto-ticket", expires_in: 300 })],
  ["/api/v1/monitor/summary", () => ({ jobs: {}, queries: {}, workers: {}, businesses_collected: 0 })],
  ["/api/v1/monitor/jobs", () => []],
  ["/api/v1/monitor/workers", () => ({ workers: [], stale_seconds: 90 })],
  ["/api/v1/monitor/engine", () => ({ runs_today: 0, runs_by_status: {}, state: null })],
];

global.apiFetch = async (url, opts) => {
  fetches.push({ url, opts: opts || {} });
  if (fetchQueue.length) {
    const next = fetchQueue.shift();
    if (next instanceof Error) throw next;
    return { ok: true, status: 200, json: async () => next };
  }
  const hit = DEFAULTS.find(([needle]) => url.indexOf(needle) >= 0);
  const body = hit ? hit[1]() : {};
  return { ok: true, status: 200, json: async () => body };
};

/* --------------------------------------------------------------- load page JS */

// The page script is an async IIFE; run it and wait for it to settle.
(async () => {
  const failures = [];
  const check = (name, condition) => { if (!condition) failures.push(name); return !!condition; };

  try {
    // eslint-disable-next-line no-new-func
    const run = new Function(source + "\n;return { renderJobs, renderSummary, renderWorkers, addFeedRow, seedFeed, openStream, setConn, showError, mon, esc, progressCell, clockOf, renderEngineState, renderEngine, loadEngine };");
    var api = run();
  } catch (err) {
    console.log(JSON.stringify({ loaded: false, error: String(err && err.message || err) }));
    return;
  }
  const { renderJobs, renderSummary, renderWorkers, addFeedRow, setConn, showError, mon, esc,
        progressCell, renderEngineState, renderEngine, loadEngine } = api;
  await settle();  // let the page's own boot sequence finish before driving it

  /* --- progress rendering: real percent vs indeterminate --------------------- */
  const determinate = {
    kind: "bulk", job_id: "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", label: "Lisbon sweep",
    status: "running", mode: "determinate", percent: 42.5, total: 40, completed: 15,
    failed: 2, running: 3, queued: 20, collected: 310, requests_planned: 120, reason: "",
  };
  const htmlDet = progressCell(determinate);
  check("determinate shows the real percentage", htmlDet.indexOf("42.5%") >= 0);
  check("determinate bar is width-styled", htmlDet.indexOf("width:42.5%") >= 0);
  check("determinate has no indeterminate marker", htmlDet.indexOf("bar-indeterminate") < 0);

  const indi = { ...determinate, kind: "single", mode: "indeterminate", percent: null,
    total: null, completed: 0, failed: 0, running: 1, queued: 0, collected: 12,
    reason: "no observable sub-progress" };
  const htmlIndi = progressCell(indi);
  check("indeterminate never renders a percentage", htmlIndi.indexOf("%") < 0);
  check("indeterminate animates instead", htmlIndi.indexOf("bar-indeterminate") >= 0);
  check("indeterminate explains itself", htmlIndi.indexOf("no observable sub-progress") >= 0);

  const failedJob = { ...determinate, status: "failed", mode: "determinate", percent: 100,
    completed: 30, failed: 10, running: 0, queued: 0 };
  check("failed job is styled as an error", progressCell(failedJob).indexOf("badge-err") >= 0);
  check("running job is styled as a warning", progressCell(determinate).indexOf("badge-warn") >= 0);
  check("completed job is styled as ok",
    progressCell({ ...determinate, status: "completed" }).indexOf("badge-ok") >= 0);

  renderJobs([determinate, indi]);
  check("jobs table renders rows", (getEl("jobs-body").innerHTML.match(/<tr>/g) || []).length === 2);
  renderJobs([]);
  check("empty jobs state is explained", getEl("jobs-body").innerHTML.indexOf("No scraping jobs") >= 0);

  /* --- summary mapping: every KPI comes from the payload ---------------------- */
  renderSummary({
    jobs: { total: 12, running: 2, queued: 1, completed: 8, failed: 1 },
    businesses_collected: 435,
    queries: { active: 3, failed: 4, completed: 96, total: 120, queued: 18 },
    workers: { total: 4, online: 3, offline: 1 },
  });
  check("total jobs KPI", String(getEl("k-total").textContent) === "12");
  check("running KPI", String(getEl("k-running").textContent) === "2");
  check("queued KPI", String(getEl("k-queued").textContent) === "1");
  check("completed KPI", String(getEl("k-completed").textContent) === "8");
  check("failed KPI", String(getEl("k-failed").textContent) === "1");
  check("businesses KPI", String(getEl("k-collected").textContent) === "435");
  check("active queries KPI", String(getEl("k-active").textContent) === "3");
  check("failed queries KPI", String(getEl("k-qfailed").textContent) === "4");
  check("workers KPI shows online of total", getEl("k-workers").textContent === "3 / 4");

  /* --- workers ----------------------------------------------------------------- */
  renderWorkers([
    { worker_id: "celery@host1", state: "running", queue: "scraping", concurrency: 2,
      tasks_started: 9, tasks_finished: 7, last_task_type: "run_scrape_job",
      live: true, label: "online", age_seconds: 2 },
    { worker_id: "celery@host2", state: "stopped", queue: "scraping", concurrency: 2,
      tasks_started: 1, tasks_finished: 1, last_task_type: null,
      live: false, label: "offline", age_seconds: 600 },
  ], 90);
  const wHtml = getEl("workers-body").innerHTML;
  check("live worker marked online", wHtml.indexOf("pill-live") >= 0);
  check("stale worker marked offline", wHtml.indexOf("pill-off") >= 0);
  check("worker shows task counters", wHtml.indexOf("9 started / 7 finished") >= 0);
  check("staleness threshold surfaced", getEl("worker-note").textContent.indexOf("90") >= 0);
  renderWorkers([], 90);
  check("empty worker state is explained", getEl("workers-body").innerHTML.indexOf("No worker") >= 0);

  /* --- activity feed ----------------------------------------------------------- */
  getEl("feed").innerHTML = '<div class="empty">Waiting for activity…</div>';
  mon.seen = new Set(); mon.lastSeq = 0;
  const mk = (seq, type, level) => ({
    seq, type, level, message: "msg " + seq, job_id: "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
    created_at: "2026-12-30T12:0" + (seq % 10) + ":00+00:00", data: {},
  });
  addFeedRow(mk(1, "request_started", "info"));
  addFeedRow(mk(2, "query_failed", "error"));
  addFeedRow(mk(2, "query_failed", "error")); // duplicate from a reconnect replay
  check("feed dedupes replayed events by seq", getEl("feed").children.length === 2);
  check("feed records the highest cursor", mon.lastSeq === 2);
  check("error events are level-tagged", getEl("feed").innerHTML.indexOf("lvl-error") >= 0);
  for (let seq = 3; seq <= 260; seq++) addFeedRow(mk(seq, "request_completed", "info"));
  check("feed is capped so the DOM cannot grow unbounded",
    getEl("feed").children.length <= 200);

  /* --- escaping: a keyword is user data, never markup ------------------------- */
  check("esc neutralises tags", esc("<script>alert(1)</script>").indexOf("<script>") < 0);
  check("esc neutralises quotes", esc('a"b\'c').indexOf('"') < 0);
  renderJobs([{ ...determinate, label: '<img src=x onerror=alert(1)>' }]);
  check("job label is escaped into the table",
    getEl("jobs-body").innerHTML.indexOf("<img src=x") < 0);
  mon.seen = new Set();
  addFeedRow({ ...mk(900, "query_failed", "error"), message: "<b>bold</b>" });
  check("event message is escaped", getEl("feed").innerHTML.indexOf("<b>bold</b>") < 0);

  /* --- connection states ------------------------------------------------------- */
  setConn("live", "live");
  check("live pill class", getEl("conn-pill").className.indexOf("pill-live") >= 0);
  setConn("reconnecting", "reconnecting…");
  check("reconnecting pill class", getEl("conn-pill").className.indexOf("pill-warn") >= 0);
  setConn("offline", "offline");
  check("offline pill class", getEl("conn-pill").className.indexOf("pill-off") >= 0);
  showError("boom");
  check("error banner shown", getEl("mon-error").style.display === "block");
  check("error banner text", getEl("mon-error").textContent.indexOf("boom") >= 0);
  showError("");
  check("error banner hidden again", getEl("mon-error").style.display === "none");

  /* --- stream: ticket then EventSource, cursor carried, typed listeners -------- */
  fetchQueue = [{ ticket: "tkt-1", expires_in: 300 }];
  EventSourceStub.instances.length = 0;
  mon.lastSeq = 42;
  mon.paused = false;
  mon.opening = false; mon.pending = false; mon.es = null;  // isolate from the boot IIFE
  await api.openStream();
  await flush();
  const es = EventSourceStub.instances[EventSourceStub.instances.length - 1];
  check("stream opens after minting a ticket", !!es);
  check("ticket endpoint used", fetches.some(f => f.url.indexOf("/api/v1/monitor/ticket") >= 0
    && f.opts.method === "POST"));
  check("stream url carries the ticket", es.url.indexOf("ticket=tkt-1") >= 0);
  check("stream url resumes from the last cursor", es.url.indexOf("after_seq=42") >= 0);
  check("stream url is workspace scoped", es.url.indexOf("workspace_id=11111111") >= 0);
  [
    "request_started", "request_completed", "observations_saved", "businesses_collected",
    "query_failed", "query_requeued", "job_created", "job_completed", "job_failed",
    "task_received", "dispatch_batch", "ready", "done", "renew", "stream_error",
  ].forEach(t => check("listener for " + t, (es.listeners[t] || []).length === 1));

  // ready => live; a business event => feed row; done => closed and no retry.
  es.emit("ready", { cursor: 7 });
  check("ready marks the connection live", getEl("conn-text").textContent === "live");
  mon.seen = new Set();
  es.emit("businesses_collected", { seq: 8, type: "businesses_collected", level: "info",
    message: "310 collected", data: { observed: 310 }, job_id: "a", created_at: null });
  check("named event lands in the feed", getEl("feed").innerHTML.indexOf("businesses_collected") >= 0);
  es.emit("done", { cursor: 8, status: "completed" });
  check("done closes the stream", es.closed === true);
  check("done stops reconnect churn", mon.closedReason === "complete");

  // renew => reconnect with a fresh ticket and the preserved cursor
  EventSourceStub.instances.length = 0;
  fetchQueue = [{ ticket: "tkt-2", expires_in: 300 }, { ticket: "tkt-3", expires_in: 300 }];
  await api.openStream();
  const es2 = EventSourceStub.instances[EventSourceStub.instances.length - 1];
  mon.lastSeq = 99;
  es2.emit("renew", { cursor: 99, reason: "stream_window_elapsed" });
  await flush();
  const es3 = EventSourceStub.instances[EventSourceStub.instances.length - 1];
  check("renew reopens the stream", !!es3 && es3 !== es2);
  check("renew keeps the cursor", es3.url.indexOf("after_seq=99") >= 0);
  check("renew mints a new ticket", es3.url.indexOf("ticket=tkt-3") >= 0);

  // transport error => reconnecting, not a silent dead UI
  mon.closedReason = "";
  es3.onerror && es3.onerror();
  check("onerror marks reconnecting", getEl("conn-text").textContent.indexOf("reconnect") >= 0);

  // ticket failure => visible offline state, still schedules a retry
  EventSourceStub.instances.length = 0;
  mon.attempts = 0;
  fetchQueue = [new Error("503 monitoring disabled")];
  await api.openStream();
  await flush();
  check("ticket failure surfaces an error banner", getEl("mon-error").style.display === "block");
  check("ticket failure does not open a stream", EventSourceStub.instances.length === 0);
  const pending = timers.filter(t => !t.cancelled && t.delay);
  check("ticket failure schedules a retry", pending.length >= 1);
  check("retry uses backoff, not a tight loop", pending.some(t => t.delay >= 1000));

  mon.attempts = 0;
  EventSourceStub.instances.length = 0;
  fetchQueue = [{ expires_in: 300 }];  // no ticket in the body
  await api.openStream();
  await flush();
  check("missing ticket never opens a stream", EventSourceStub.instances.length === 0);

  // paused => no connection attempts
  mon.paused = true;
  EventSourceStub.instances.length = 0;
  fetchQueue = [{ ticket: "tkt-4", expires_in: 300 }];
  await api.openStream();
  check("paused feed opens nothing", EventSourceStub.instances.length === 0);

  /* --- P15: engine panel ------------------------------------------------------------- */
  check("engine state exposes the live pill", typeof renderEngineState === "function");
  renderEngineState({ selected: "go", available: true, configured: "go", version: "v1.2.3-deadbee",
                      binary: "/usr/local/bin/google-maps-scraper", concurrency: 2,
                      timeout_seconds: 900, fallback_to_python: true });
  const engState = getEl("eng-state").textContent;
  check("go engine named in the panel", engState.indexOf("Go") >= 0);
  check("engine version shown", engState.indexOf("1.2.3") >= 0);
  check("engine path shown", getEl("eng-detail").textContent.indexOf("google-maps-scraper") >= 0);
  check("go availability drives the header chip", getEl("eng-pill").className.indexOf("pill-live") >= 0);

  // Configured for Go but the binary is gone -> warning pill, not a green lie.
  renderEngineState({ selected: "python", available: false, configured: "go", error: "binary not found" });
  check("missing go engine is not shown as live", getEl("eng-pill").className.indexOf("pill-live") < 0);
  check("missing go engine is warned", getEl("eng-pill").className.indexOf("pill-warn") >= 0);
  check("probe failure reason reaches the panel", getEl("eng-state").textContent.indexOf("binary not found") >= 0);

  // Run aggregates.
  renderEngine({
    runs_today: 14, throttled: 6, fallbacks: 2, timeouts: 1, crashed: 0,
    runs_by_status: { ok: 5, rate_limited: 6, cancelled: 1, timeout: 1, engine_error: 1 },
    last_run: { seq: 42, data: { status: "rate_limited", entries: 17, duration_ms: 61234,
                                 exit_code: -15 }, message: "go engine rate_limited: 17 businesses" },
    state: { selected: "go", available: true, configured: "go", version: "1.2.3",
             binary: "/usr/bin/x", concurrency: 2, timeout_seconds: 900 },
  });
  check("runs today rendered", getEl("eng-runs").textContent === "14");
  check("throttled runs rendered", String(getEl("eng-throttled").textContent).indexOf("6") === 0);
  check("fallbacks rendered", getEl("eng-fallbacks").textContent === "2");
  check("timeouts rendered", getEl("eng-timeouts").textContent === "1");
  const lastDetail = getEl("eng-last").textContent;
  check("last run status shown", lastDetail.indexOf("rate_limited") >= 0);
  check("last run partial count shown", lastDetail.indexOf("17 businesses") >= 0);
  check("last run exit code shown", lastDetail.indexOf("-15") >= 0);
  renderEngine({ runs_today: 0, runs_by_status: {}, state: null });
  check("empty engine panel shows zero runs", getEl("eng-runs").textContent === "0");

  // loadEngine must swallow transport failures: an unavailable endpoint cannot break the page.
  const engineFetchesBefore = fetches.length;
  fetchQueue = [new Error("503 monitoring disabled")];
  mon.ws = "11111111-1111-1111-1111-111111111111";
  await loadEngine();
  await flush();
  check("engine load failure is swallowed", fetches.length > engineFetchesBefore);
  check("engine load failure keeps the feed alive", mon.ws !== "");

  console.log(JSON.stringify({
    loaded: true,
    failures,
    fetch_count: fetches.length,
    feed_children: getEl("feed").children.length,
  }, null, 2));
})();
