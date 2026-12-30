"""P14 L2 tests: monitoring endpoints, SSE resumability, stream tickets, workspace isolation.

DB-less, matching this repository's test style: one scripted fake session drives both the
request-scoped reads and the stream's per-poll reads, FastAPI ``TestClient`` consumes the SSE
body to completion, and tickets are really signed.

Boundary: these tests prove the HTTP contract — cursor replay, scoping, terminal handling,
headers, failure signalling. They cannot prove behaviour against a live PostgreSQL scrape job;
that verification is L4 and is not claimed here.
"""

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.api.v1 import monitor as monitor_module
from app.api.v1.monitor import _event_stream, _sse
from app.auth.security import (
    STREAM_TICKET_TTL_SECONDS,
    create_access_token,
    create_refresh_token,
    create_stream_ticket,
    decode_token,
)
from app.core.config import get_settings
from app.core.db import get_db
from app.main import create_app

WS = uuid.uuid4()
OTHER_WS = uuid.uuid4()
JOB = uuid.uuid4()
PARENT = uuid.uuid4()
USER_ID = 7
T0 = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)

MEMBER = SimpleNamespace(role="owner", user_id=USER_ID, workspace_id=WS)


def event(seq: int, *, event_type: str = "request_completed", level: str = "info") -> Any:
    return SimpleNamespace(
        seq=seq,
        job_id=JOB,
        parent_job_id=PARENT,
        event_type=event_type,
        level=level,
        message=f"event {seq}",
        data={"n": seq},
        created_at=T0 + timedelta(seconds=seq),
    )


class FakeSession:
    """Scripts results by the table a statement touches, and records every statement.

    Recording compiled SQL plus params is what lets these tests assert the things that
    actually matter here: workspace scoping is in the WHERE clause, and the snapshot
    endpoints do not fan out one query per job.
    """

    def __init__(
        self,
        *,
        member: Any = MEMBER,
        job_exists: bool = True,
        event_pages: list[list[Any]] | None = None,
        job_status: str | None = None,
        workers: list[Any] | None = None,
        parent_rows: list[Any] | None = None,
        single_rows: list[Any] | None = None,
        engine_rows: list[Any] | None = None,
        engine_last: Any = None,
        raise_on_events: bool = False,
    ) -> None:
        self.member = member
        self.job_exists = job_exists
        self.event_pages = list(event_pages or [])
        self.job_status = job_status
        self.workers = workers or []
        self.parent_rows = parent_rows or []
        self.single_rows = single_rows or []
        self.engine_rows = engine_rows or []
        self.engine_last = engine_last
        self.raise_on_events = raise_on_events
        self.parent_status = [("running", 2), ("completed", 5), ("failed", 1)]
        self.single_status = [("queued", 1), ("completed", 3)]
        self.query_totals = (120, 96, 4, 2, 18)
        self.collected_parent = 410
        self.collected_single = 25
        self.events_today = 42
        self.max_seq = max((e.seq for page in self.event_pages for e in page), default=0)
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.event_reads = 0
        self.opens = 0
        self.closes = 0

    def query(self, model: Any) -> "_Query":
        """`load_progress` reads through the legacy Query API; support it too."""
        return _Query(self, model)

    # --- session protocol -------------------------------------------------------
    def __enter__(self) -> "FakeSession":
        self.opens += 1
        return self

    def __exit__(self, *exc: object) -> None:
        self.closes += 1

    def close(self) -> None:
        self.closes += 1

    def execute(self, stmt: Any) -> Any:
        text = str(stmt.compile())
        try:
            params = dict(stmt.compile().params or {})
        except Exception:  # noqa: BLE001 - some statements cannot render params
            params = {}
        self.calls.append((text, params))
        low = " ".join(text.lower().split())

        if "workspace_members" in low:
            return _Result(one_or_none=self.member)
        if "scrape_worker_heartbeats" in low:
            # list_workers() reads tuples through .all(), not .scalars().
            return _Result(pairs=self.workers)

        if "scrape_job_events" in low:
            if self.raise_on_events:
                raise RuntimeError("connection to server at postgres failed")
            self.event_reads += 1
            # P15 engine aggregates are also reads of the events table, so they must be matched
            # before a stream page. The event type is a bind parameter, never SQL text.
            if "engine_reported" in params.values():
                if "group by" in low:
                    return _Result(pairs=self.engine_rows)
                return _Result(
                    one_or_none=self.engine_last,
                    rows=[self.engine_last] if self.engine_last is not None else [],
                )
            if "count(*)" in low:
                return _Result(one=self.events_today)
            if "max(" in low:
                return _Result(one=self.max_seq)
            return _Result(rows=self.event_pages.pop(0) if self.event_pages else [])

        # Grouped status tallies (summary) vs. one job's status scalar (stream) vs. row lists.
        if "group by" in low:
            if "bulk_scrape_jobs" in low:
                return _Result(pairs=self.parent_status)
            return _Result(pairs=self.single_status)
        if "sum(bulk_scrape_jobs.total_keywords)" in low:
            return _Result(one=self.query_totals)
        if "sum(bulk_scrape_jobs.businesses_collected)" in low:
            return _Result(one=self.collected_parent)
        if "sum(scrape_job_metadata.result_count)" in low:
            return _Result(one=self.collected_single)
        if "order by" in low:  # whole-row list queries
            if "bulk_scrape_jobs" in low:
                return _Result(rows=self.parent_rows)
            return _Result(rows=self.single_rows)
        if "bulk_scrape_jobs.id = :" in low:
            return _Result(one_or_none=PARENT if self.job_exists else None)
        if "scrape_job_metadata.id = :" in low:
            if "scrape_job_metadata.status" in low:
                return _Result(one_or_none=self.job_status)
            return _Result(one_or_none=JOB if self.job_exists else None)
        if "bulk_scrape_jobs.status" in low:
            return _Result(one_or_none=self.job_status)
        if "scrape_job_metadata.status" in low:
            return _Result(one_or_none=self.job_status)
        return _Result()


class _Query:
    def __init__(self, session: "FakeSession", model: Any) -> None:
        self.session = session
        self.model = model

    def filter(self, *args: Any) -> "_Query":
        return self

    def one_or_none(self) -> Any:
        from app.models.bulk_job import BulkScrapeJob

        if self.model is BulkScrapeJob:
            return self.session.parent_rows[0] if self.session.parent_rows else None
        return self.session.single_rows[0] if self.session.single_rows else None


class _Scalars:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def __iter__(self) -> Any:
        return iter(self._rows)

    def all(self) -> list[Any]:
        return list(self._rows)


class _Result:
    """Stands in for a SQLAlchemy CursorResult with the few methods the code uses."""

    def __init__(
        self,
        *,
        rows: list[Any] | None = None,
        pairs: list[Any] | None = None,
        one: Any = None,
        one_or_none: Any = None,
    ) -> None:
        self._rows = rows or []
        self._pairs = pairs or []
        self._one = one
        self._one_or_none = one_or_none

    def scalars(self) -> Any:
        # SQLAlchemy's ScalarResult is both iterable and .all()-able; production code uses
        # both idioms, so the fake has to be as well.
        return _Scalars(self._rows)

    def all(self) -> list[Any]:
        return self._pairs

    def one(self) -> Any:
        return self._one

    def one_or_none(self) -> Any:
        return self._one_or_none

    def scalar(self) -> Any:
        return self._one

    def scalar_one(self) -> Any:
        return self._one

    def scalar_one_or_none(self) -> Any:
        return self._one_or_none


def _client(session: FakeSession) -> TestClient:
    app = create_app()
    app.dependency_overrides[get_db] = lambda: session
    return TestClient(app)


def auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(USER_ID)}"}


@pytest.fixture
def fast_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep stream tests instant regardless of configured poll/window values."""
    settings = get_settings()
    monkeypatch.setattr(settings, "monitor_sse_poll_seconds", 0.001)
    monkeypatch.setattr(settings, "monitor_sse_max_seconds", 1)
    monkeypatch.setattr(settings, "monitor_sse_keepalive_polls", 1)
    monkeypatch.setattr(settings, "monitor_sse_batch_size", 200)


@pytest.fixture
def stream_factory(monkeypatch: pytest.MonkeyPatch):  # noqa: ANN201
    """Route the SSE generator's per-poll sessions to a given FakeSession."""
    def install(session: FakeSession) -> FakeSession:
        monkeypatch.setattr(
            monitor_module, "get_session_factory", lambda *a, **k: (lambda: session)
        )
        return session

    return install


# --------------------------------------------------------------------------------------
# Auth, authorization, kill switch
# --------------------------------------------------------------------------------------

READ_PATHS = [
    "/api/v1/monitor/summary",
    "/api/v1/monitor/jobs",
    f"/api/v1/monitor/jobs/{JOB}",
    "/api/v1/monitor/workers",
    f"/api/v1/monitor/jobs/{JOB}/events",
    f"/api/v1/monitor/parents/{PARENT}/events",
    "/api/v1/monitor/events",
]


@pytest.mark.parametrize("path", READ_PATHS)
def test_anonymous_requests_are_rejected(path: str) -> None:
    resp = _client(FakeSession()).get(f"{path}?workspace_id={WS}")
    assert resp.status_code == 401, path


def test_anonymous_ticket_request_is_rejected() -> None:
    resp = _client(FakeSession()).post(f"/api/v1/monitor/ticket?workspace_id={WS}")
    assert resp.status_code == 401


@pytest.mark.parametrize("path", READ_PATHS + ["/api/v1/monitor/ticket"])
def test_non_members_are_denied(path: str) -> None:
    session = FakeSession(member=None)
    client = _client(session)
    verb = client.post if path.endswith("/ticket") else client.get
    resp = verb(f"{path}?workspace_id={WS}", headers=auth())
    assert resp.status_code == 403, path


@pytest.mark.parametrize("path", ["/api/v1/monitor/summary", "/api/v1/monitor/events"])
def test_disabled_monitoring_is_loud_not_empty(monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    """Silent zeros would read as an idle workspace; 503 says why."""
    monkeypatch.setattr(get_settings(), "monitor_enabled", False)
    resp = _client(FakeSession()).get(f"{path}?workspace_id={WS}", headers=auth())
    assert resp.status_code == 503
    assert "MONITOR_ENABLED" in resp.json()["detail"]


# --------------------------------------------------------------------------------------
# Snapshots
# --------------------------------------------------------------------------------------


def test_summary_reports_every_number_the_dashboard_needs() -> None:
    resp = _client(FakeSession()).get(
        f"/api/v1/monitor/summary?workspace_id={WS}", headers=auth()
    )
    body = resp.json()
    assert body["jobs"]["total"] == 12  # 8 bulk parents + 4 single-keyword jobs
    assert body["jobs"]["running"] == 2
    assert body["jobs"]["queued"] == 1
    assert body["jobs"]["completed"] == 8
    assert body["jobs"]["failed"] == 1
    assert body["businesses_collected"] == 435
    assert body["queries"] == {
        "total": 120, "completed": 96, "failed": 4, "active": 2, "queued": 18,
    }
    assert body["workers"] == {"total": 0, "online": 0, "offline": 0}
    assert body["generated_at"]


def test_summary_uses_grouped_queries_not_one_per_job() -> None:
    session = FakeSession()
    _client(session).get(f"/api/v1/monitor/summary?workspace_id={WS}", headers=auth())
    grouped = [c for c in session.calls if "GROUP BY" in c[0].upper()]
    assert len(grouped) == 2, "one grouped status tally per job table"
    assert len(session.calls) <= 12, f"query count should not scale with data: {len(session.calls)}"


def test_every_job_read_is_scoped_to_the_workspace() -> None:
    session = FakeSession()
    _client(session).get(f"/api/v1/monitor/summary?workspace_id={WS}", headers=auth())
    bound = [str(v) for _t, params in session.calls for v in params.values()]
    assert bound.count(str(WS)) >= 3, "job queries must filter workspace_id"
    assert str(OTHER_WS) not in bound


def test_jobs_list_derives_progress_from_real_counters() -> None:
    parent = SimpleNamespace(
        id=PARENT, name="Lisbon sweep", status="running", total_keywords=10, queued_count=4,
        running_count=2, completed_count=3, failed_count=1, businesses_collected=77,
        requests_planned=40, created_at=T0, started_at=None, finished_at=None,
    )
    single = SimpleNamespace(
        id=JOB, keyword="dentist mumbai", status="running", result_count=9, parent_id=None,
        requests_planned=1, created_at=T0 + timedelta(minutes=30),
        started_at=None, finished_at=None,
    )
    session = FakeSession(parent_rows=[parent], single_rows=[single])
    rows = _client(session).get(f"/api/v1/monitor/jobs?workspace_id={WS}", headers=auth()).json()
    by_kind = {r["kind"]: r for r in rows}
    assert set(by_kind) == {"bulk", "single"}
    # Bulk: total is knowable, so percent comes from completed+failed over total.
    assert by_kind["bulk"]["mode"] == "determinate"
    assert by_kind["bulk"]["percent"] == 40.0
    assert by_kind["bulk"]["collected"] == 77
    assert by_kind["bulk"]["label"] == "Lisbon sweep"
    # Single mid-flight: no observable sub-progress => indeterminate, never an invented 50%.
    assert by_kind["single"]["mode"] == "indeterminate"
    assert by_kind["single"]["percent"] is None
    assert by_kind["single"]["reason"]


def test_jobs_list_is_most_recent_first_and_capped() -> None:
    parents = [
        SimpleNamespace(
            id=uuid.uuid4(), name=f"p{i}", status="completed", total_keywords=1, queued_count=0,
            running_count=0, completed_count=1, failed_count=0, businesses_collected=0,
            requests_planned=1, created_at=T0 + timedelta(minutes=i),
            started_at=None, finished_at=None,
        )
        for i in range(5)
    ]
    session = FakeSession(parent_rows=parents)
    rows = _client(session).get(
        f"/api/v1/monitor/jobs?workspace_id={WS}&limit=3", headers=auth()
    ).json()
    assert len(rows) == 3
    assert [r["label"] for r in rows] == ["p4", "p3", "p2"]


def test_job_detail_returns_progress_cursor_events_and_workers() -> None:
    child = SimpleNamespace(
        id=JOB, keyword="cafe lisbon", status="completed", result_count=12, parent_id=PARENT,
        requests_planned=6, created_at=T0, started_at=T0, finished_at=T0,
    )
    worker = SimpleNamespace(
        worker_id="celery@host", hostname="host", state="running", pid=1, queue="scraping",
        concurrency=2, tasks_started=3, tasks_finished=2, last_task_type="run_scrape_job",
        last_seen_at=T0, age_seconds=2.0, live=True, label="online",
    )
    session = FakeSession(
        single_rows=[child],
        event_pages=[[event(11), event(12)]],
        workers=[(worker, timedelta(seconds=2), True)],
    )
    resp = _client(session).get(
        f"/api/v1/monitor/jobs/{JOB}?workspace_id={WS}", headers=auth()
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["terminal"] is True
    assert body["cursor"] == 12
    assert [e["seq"] for e in body["events"]] == [11, 12]
    assert body["events"][0]["type"] == "request_completed"
    assert body["progress"]["job_id"] == str(JOB)
    assert body["workers"][0]["worker_id"] == "celery@host"


def test_job_detail_404s_for_a_job_in_another_workspace() -> None:
    session = FakeSession(job_exists=False)
    resp = _client(session).get(
        f"/api/v1/monitor/jobs/{JOB}?workspace_id={WS}", headers=auth()
    )
    assert resp.status_code == 404


def test_workers_endpoint_classifies_liveness() -> None:
    live = SimpleNamespace(
        worker_id="celery@a", hostname="a", state="running", pid=1, queue="scraping",
        concurrency=2, tasks_started=5, tasks_finished=5, last_task_type="t",
        last_seen_at=T0, age_seconds=1.0, live=True, label="online",
    )
    session = FakeSession(workers=[(live, timedelta(seconds=1), True)])
    body = _client(session).get(f"/api/v1/monitor/workers?workspace_id={WS}", headers=auth()).json()
    assert body["online"] == 1 and body["offline"] == 0
    assert body["workers"][0]["worker_id"] == "celery@a"
    assert body["stale_seconds"] == get_settings().monitor_worker_stale_seconds


# --------------------------------------------------------------------------------------
# Stream tickets
# --------------------------------------------------------------------------------------


def test_ticket_is_short_lived_and_bound_to_one_workspace() -> None:
    resp = _client(FakeSession()).post(
        f"/api/v1/monitor/ticket?workspace_id={WS}", headers=auth()
    )
    body = resp.json()
    payload = decode_token(body["ticket"], expected_type="stream")
    assert payload["sub"] == USER_ID
    assert payload["wid"] == str(WS)
    assert body["expires_in"] == STREAM_TICKET_TTL_SECONDS


@pytest.mark.parametrize("kind", ["access", "refresh"])
def test_long_lived_tokens_are_not_stream_tickets(kind: str) -> None:
    """A 1-hour credential must never be droppable into a URL to read a stream."""
    token = (
        create_access_token(USER_ID, workspace_id=str(WS))
        if kind == "access"
        else create_refresh_token(USER_ID, workspace_id=str(WS))
    )
    resp = _client(FakeSession()).get(f"/api/v1/monitor/events?workspace_id={WS}&ticket={token}")
    assert resp.status_code == 401


def test_ticket_for_another_workspace_cannot_stream_this_one() -> None:
    """The isolation requirement, expressed as the request it must refuse."""
    foreign = create_stream_ticket(USER_ID, workspace_id=str(OTHER_WS), ttl_seconds=120)
    resp = _client(FakeSession()).get(
        f"/api/v1/monitor/events?workspace_id={WS}&ticket={foreign}"
    )
    assert resp.status_code == 403


def test_tampered_ticket_is_rejected() -> None:
    ticket = create_stream_ticket(USER_ID, workspace_id=str(WS), ttl_seconds=120)[:-2] + "zz"
    resp = _client(FakeSession()).get(f"/api/v1/monitor/events?workspace_id={WS}&ticket={ticket}")
    assert resp.status_code == 401


def test_expired_ticket_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    ticket = create_stream_ticket(USER_ID, workspace_id=str(WS), ttl_seconds=-1)
    resp = _client(FakeSession()).get(f"/api/v1/monitor/events?workspace_id={WS}&ticket={ticket}")
    assert resp.status_code == 401


def test_membership_is_rechecked_even_with_a_valid_ticket() -> None:
    """Revoking access must stop a stream that still holds an unexpired ticket."""
    ticket = create_stream_ticket(USER_ID, workspace_id=str(WS), ttl_seconds=120)
    resp = _client(FakeSession(member=None)).get(
        f"/api/v1/monitor/events?workspace_id={WS}&ticket={ticket}"
    )
    assert resp.status_code == 403


def test_a_valid_workspace_ticket_can_open_the_stream() -> None:
    ticket = create_stream_ticket(USER_ID, workspace_id=str(WS), ttl_seconds=120)
    session = FakeSession(event_pages=[[]], job_status=None)
    resp = _client(session).get(f"/api/v1/monitor/events?workspace_id={WS}&ticket={ticket}")
    # 200 with an event-stream body: here the window elapses, which is the correct end.
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")


# --------------------------------------------------------------------------------------
# The stream generator
# --------------------------------------------------------------------------------------


def _run(session: FakeSession, **kwargs: Any) -> str:
    args: dict[str, Any] = {
        "workspace_id": WS,
        "job_id": None,
        "parent_job_id": None,
        "cursor": 0,
        "session_factory": lambda: session,
        "poll_seconds": 0,
        "batch": 200,
        "max_seconds": 5,
        "keepalive_polls": 1,
    }
    args.update(kwargs)
    return "".join(_event_stream(**args))


def test_stream_replays_exactly_what_follows_the_cursor() -> None:
    session = FakeSession(event_pages=[[event(6), event(7)], []], job_status="completed")
    body = _run(session, cursor=5, job_id=JOB)
    assert [line for line in body.splitlines() if line.startswith("id:")] == ["id: 6", "id: 7"]
    assert "event: done" in body


def test_stream_reads_are_strictly_after_the_cursor() -> None:
    session = FakeSession(event_pages=[[]], job_status="completed")
    _run(session, cursor=42, job_id=JOB)
    cursors = [p.get("seq_1") for t, p in session.calls if "scrape_job_events" in t]
    assert cursors and set(cursors) == {42}


def test_stream_advances_the_cursor_as_it_emits() -> None:
    """Each poll must ask for events after the highest id it has already delivered."""
    session = FakeSession(
        event_pages=[[event(1), event(2)], [event(3)], []], job_status="completed"
    )
    body = _run(session, cursor=0, job_id=JOB)
    assert "id: 3" in body
    cursors = [p.get("seq_1") for t, p in session.calls if "scrape_job_events" in t]
    # poll1 from 0 -> two rows; poll2 from 2 -> one row; poll3 from 3 -> empty, job terminal.
    assert cursors == [0, 2, 3]


def test_stream_drains_a_backlog_without_sleeping_between_pages() -> None:
    session = FakeSession(
        event_pages=[
            [event(i) for i in range(1, 4)],
            [event(i) for i in range(4, 7)],
            [],
        ],
        job_status="completed",
    )
    body = _run(session, batch=3, job_id=JOB)
    assert all(f"id: {i}\n" in body for i in range(1, 7))
    assert session.event_reads == 3


def test_terminal_job_stream_ends_with_done() -> None:
    session = FakeSession(event_pages=[[]], job_status="failed")
    body = _run(session, job_id=JOB)
    assert "event: done" in body
    assert '"status":"failed"' in body


def test_running_job_stream_ends_with_renew_not_done() -> None:
    """An unfinished job must tell the client to reconnect, never pretend to be over."""
    session = FakeSession(event_pages=[[], [], []], job_status="running")
    body = _run(session, job_id=JOB, max_seconds=0)
    assert "event: renew" in body
    assert "event: done" not in body


def test_workspace_stream_never_claims_completion() -> None:
    session = FakeSession(event_pages=[[], []], job_status=None)
    body = _run(session, max_seconds=0)
    assert "event: done" not in body


def test_idle_stream_keeps_the_connection_alive() -> None:
    session = FakeSession(event_pages=[[], [], []], job_status=None)
    # A short window keeps the test fast; poll_seconds=0 means many polls fit inside it.
    body = _run(session, keepalive_polls=1, max_seconds=0.05)
    assert ": keep-alive" in body


def test_a_failed_read_becomes_an_error_frame_not_a_hang() -> None:
    session = FakeSession(raise_on_events=True)
    body = _run(session)
    assert "event: stream_error" in body
    assert "postgres" in body


def test_stream_sessions_are_closed_after_each_poll() -> None:
    session = FakeSession(event_pages=[[event(1)], []], job_status="completed")
    _run(session, job_id=JOB)
    assert session.opens >= 2  # one short session per poll
    assert session.closes == session.opens  # and none of them leak


def test_frames_are_well_formed_sse() -> None:
    frame = _sse("businesses_collected", {"seq": 9, "message": "3 collected"}, event_id=9)
    assert frame.startswith("id: 9\nevent: businesses_collected\n")
    assert frame.endswith("\n\n")
    assert json.loads(frame.split("data: ", 1)[1].strip())["seq"] == 9


def test_event_payload_keeps_the_wire_shape_from_l1() -> None:
    session = FakeSession(event_pages=[[event(5, event_type="query_failed", level="error")]],
                          job_status="completed")
    body = _run(session, job_id=JOB)
    data = json.loads([line for line in body.splitlines() if line.startswith("data: ")][1][6:])
    assert data["type"] == "query_failed"
    assert data["level"] == "error"
    assert data["job_id"] == str(JOB)
    assert data["created_at"].startswith("2026-12-30")


# --------------------------------------------------------------------------------------
# SSE over HTTP
# --------------------------------------------------------------------------------------


def test_http_sse_sets_stream_headers(
    fast_stream: None, stream_factory: Any
) -> None:
    session = stream_factory(FakeSession(event_pages=[[event(3)], []], job_status="completed"))
    client = _client(FakeSession())
    resp = client.get(
        f"/api/v1/monitor/jobs/{JOB}/events?workspace_id={WS}&after_seq=0", headers=auth()
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    assert "no-cache" in resp.headers["cache-control"]
    assert resp.headers.get("x-accel-buffering") == "no"
    assert "id: 3" in resp.text
    assert session.event_reads >= 1, "the stream must read through its own session"


def test_http_sse_honours_the_last_event_id_header(
    fast_stream: None, stream_factory: Any
) -> None:
    """Reconnect path: the browser resends the header, we resume after it."""
    stream_factory(FakeSession(event_pages=[[event(8)], []], job_status="completed"))
    client = _client(FakeSession())
    resp = client.get(
        f"/api/v1/monitor/jobs/{JOB}/events?workspace_id={WS}",
        headers={**auth(), "Last-Event-ID": "7"},
    )
    assert "id: 8" in resp.text
    assert "id: 7" not in resp.text


def test_http_sse_honours_an_explicit_cursor_query(
    fast_stream: None, stream_factory: Any
) -> None:
    stream_factory(FakeSession(event_pages=[[event(9)], []], job_status="completed"))
    client = _client(FakeSession())
    resp = client.get(
        f"/api/v1/monitor/jobs/{JOB}/events?workspace_id={WS}&after_seq=8", headers=auth()
    )
    assert "id: 9" in resp.text


def test_http_sse_rejects_a_foreign_job_id_before_streaming(
    fast_stream: None, stream_factory: Any
) -> None:
    stream_factory(FakeSession(event_pages=[[event(1)]], job_status="completed"))
    client = _client(FakeSession(job_exists=False))
    resp = client.get(f"/api/v1/monitor/jobs/{JOB}/events?workspace_id={WS}", headers=auth())
    assert resp.status_code == 404


def test_http_parent_stream_scopes_children_by_parent_job_id(
    fast_stream: None, stream_factory: Any
) -> None:
    session = stream_factory(FakeSession(event_pages=[[]], job_status="completed"))
    client = _client(FakeSession())
    resp = client.get(
        f"/api/v1/monitor/parents/{PARENT}/events?workspace_id={WS}&after_seq=0", headers=auth()
    )
    assert resp.status_code == 200
    reads = [t for t, _p in session.calls if "scrape_job_events" in t]
    assert reads and "parent_job_id" in reads[0]


def test_http_workspace_stream_carries_no_job_filter(
    fast_stream: None, stream_factory: Any
) -> None:
    session = stream_factory(FakeSession(event_pages=[[], []], job_status=None))
    client = _client(FakeSession())
    resp = client.get(f"/api/v1/monitor/events?workspace_id={WS}&after_seq=0", headers=auth())
    assert resp.status_code == 200
    reads = [t for t, _p in session.calls if "scrape_job_events" in t]
    assert reads and "job_id" not in reads[0].split("WHERE")[1]


def test_stream_is_replayable_after_a_second_reconnect(
    fast_stream: None, stream_factory: Any
) -> None:
    """Three reconnects, one cursor each: the client sees every event exactly once overall."""
    seen: list[int] = []
    client = _client(FakeSession())
    for cursor in (0, 2, 4):
        stream_factory(
            FakeSession(event_pages=[[event(i) for i in range(cursor + 1, cursor + 3)], []],
                        job_status="completed")
        )
        body = client.get(
            f"/api/v1/monitor/jobs/{JOB}/events?workspace_id={WS}",
            headers={**auth(), "Last-Event-ID": str(cursor)},
        ).text
        seen += [int(line[4:]) for line in body.splitlines() if line.startswith("id: ")]
    assert seen == [1, 2, 3, 4, 5, 6]


# --------------------------------------------------------------------------------------
# P15: Go engine status
# --------------------------------------------------------------------------------------


class _StubProbe:
    """Stands in for the binary availability check so the test is about the API, not the host."""

    def __init__(self, **kwargs: Any) -> None:
        self.available = kwargs.get("available", True)
        self.path = kwargs.get("path", "/usr/local/bin/google-maps-scraper")
        self.version = kwargs.get("version", "v1.2.3-abc1234")
        self.error = kwargs.get("error", "")


def _stub_engine(monkeypatch: pytest.MonkeyPatch, **probe: Any) -> None:
    from app.scraping.goengine import binary as go_binary

    monkeypatch.setattr(go_binary, "probe", lambda settings, force=False: _StubProbe(**probe))
    monkeypatch.setattr(
        go_binary,
        "resolve_engine",
        lambda settings, force=False: "go" if probe.get("available", True) else "python",
    )


def test_summary_reports_which_engine_this_deployment_will_use(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_engine(monkeypatch)
    resp = _client(FakeSession()).get(f"/api/v1/monitor/summary?workspace_id={WS}", headers=auth())
    engine = resp.json()["engine"]

    assert engine["selected"] == "go"
    assert engine["available"] is True
    assert engine["version"] == "v1.2.3-abc1234"
    assert engine["binary"] == "/usr/local/bin/google-maps-scraper"
    # The summary carries availability only; run aggregates live on their own endpoint so this
    # fast-polled endpoint stays free of extra queries.
    assert "runs_today" not in engine


def test_summary_still_answers_when_the_probe_explodes(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.scraping.goengine import binary as go_binary

    def explode(settings: Any, force: bool = False) -> Any:
        raise RuntimeError("binary hung")

    monkeypatch.setattr(go_binary, "probe", explode)
    resp = _client(FakeSession()).get(f"/api/v1/monitor/summary?workspace_id={WS}", headers=auth())

    assert resp.status_code == 200
    engine = resp.json()["engine"]
    assert engine["available"] is False
    assert engine["selected"] == "python"
    assert "engine probe failed" in engine["error"]


def test_engine_endpoint_counts_reported_runs_by_outcome() -> None:
    last = event(900, event_type="engine_reported")
    session = FakeSession(
        # (status, fallback flag, count) exactly as the grouped query returns them
        engine_rows=[("ok", "true", 3), ("rate_limited", "false", 2), ("cancelled", None, 1)],
        engine_last=last,
    )
    resp = _client(session).get(f"/api/v1/monitor/engine?workspace_id={WS}", headers=auth())
    body = resp.json()

    assert resp.status_code == 200
    assert body["runs_today"] == 6
    assert body["runs_by_status"] == {"ok": 3, "rate_limited": 2, "cancelled": 1}
    assert body["throttled"] == 2
    assert body["cancelled"] == 1
    assert body["fallbacks"] == 3
    assert body["timeouts"] == 0
    assert body["last_run"]["seq"] == 900
    # last_run reuses the exact SSE wire form ("type", not "event_type"), so the dashboard can
    # feed it through the same renderer as the live stream.
    assert body["last_run"]["type"] == "engine_reported"
    assert body["last_run"]["data"] == {"n": 900}
    assert body["state"]["selected"] in {"go", "python"}


def test_engine_endpoint_is_empty_but_valid_when_no_run_reported() -> None:
    body = (
        _client(FakeSession())
        .get(f"/api/v1/monitor/engine?workspace_id={WS}", headers=auth())
        .json()
    )
    assert body["runs_today"] == 0
    assert body["runs_by_status"] == {}
    assert body["last_run"] is None


def test_anonymous_engine_request_is_rejected() -> None:
    resp = _client(FakeSession()).get(f"/api/v1/monitor/engine?workspace_id={WS}")
    assert resp.status_code == 401


def test_non_member_engine_request_is_denied() -> None:
    resp = _client(FakeSession(member=None)).get(
        f"/api/v1/monitor/engine?workspace_id={WS}", headers=auth()
    )
    assert resp.status_code == 403


def test_disabled_monitoring_hides_the_engine_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "monitor_enabled", False)
    resp = _client(FakeSession()).get(f"/api/v1/monitor/engine?workspace_id={WS}", headers=auth())
    assert resp.status_code == 503
    assert "MONITOR_ENABLED" in resp.json()["detail"]


def test_engine_reads_are_scoped_to_the_workspace() -> None:
    session = FakeSession(engine_rows=[("ok", None, 1)])
    _client(session).get(f"/api/v1/monitor/engine?workspace_id={WS}", headers=auth())
    engine_calls = [
        " ".join(text.lower().split())
        for text, params in session.calls
        if "engine_reported" in params.values()
    ]
    assert len(engine_calls) == 2, "one grouped tally and one last-run read"
    for text in engine_calls:
        assert "scrape_job_events.workspace_id = " in text
