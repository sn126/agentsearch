"""Run timing (emit timestamps, per-phase breakdown) and optional OpenTelemetry tracing. Unit tests: no infra."""
import builtins
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from agentsearch import runlog, timing, tracing
from agentsearch.types import RunEvent

# ---------------------------------------------------------------- fakes for Valkey and Postgres


class FakeValkey:
    def __init__(self):
        self.streams: dict[str, list[tuple[str, dict]]] = {}
        self.counters: dict[str, int] = {}

    async def incr(self, k):
        self.counters[k] = self.counters.get(k, 0) + 1
        return self.counters[k]

    async def xadd(self, k, fields, id):
        self.streams.setdefault(k, []).append((id, {f: str(v) for f, v in fields.items()}))

    async def expire(self, k, ttl):
        return True

    async def xrange(self, k, min="-", max="+"):
        entries = self.streams.get(k, [])
        if min.startswith("("):
            after = int(min[1:].split("-")[0])
            entries = [e for e in entries if int(e[0].split("-")[0]) > after]
        return list(entries)

    async def exists(self, k):
        return int(k in self.streams)

    async def delete(self, k):
        self.counters.pop(k, None)
        self.streams.pop(k, None)


class FakePG:
    def __init__(self):
        self.rows: list[tuple[str, tuple]] = []
        self.stored: list[dict] = []  # rows returned by SELECT ... FROM run_event

    def conn(self):
        pg = self

        class Cur:
            async def executemany(self, sql, params):
                pg.rows.extend((sql, tuple(p)) for p in params)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        class Result:
            async def fetchall(self):
                return list(pg.stored)

        class Conn:
            def cursor(self):
                return Cur()

            async def execute(self, sql, params=()):
                if sql.lstrip().upper().startswith("INSERT"):
                    pg.rows.append((sql, tuple(params)))
                return Result()

        @asynccontextmanager
        async def tenant_conn(_tid):
            yield Conn()

        return tenant_conn


@pytest.fixture
def stores(monkeypatch):
    v, pg = FakeValkey(), FakePG()
    monkeypatch.setattr(runlog, "_client", v)
    monkeypatch.setattr(runlog.db, "tenant_conn", pg.conn())
    return v, pg


async def test_emit_ts_is_stamped_and_survives_flush(stores, monkeypatch):
    v, pg = stores
    tid, rid = uuid4(), str(uuid4())
    clock = iter([1_765_000_000_000, 1_765_000_002_500])
    monkeypatch.setattr(runlog, "now_ms", lambda: next(clock))
    await runlog.append(rid, "state", {"state": "running"})
    await runlog.append(rid, "tool_result", {"name": "search", "duration_ms": 12.5})
    assert v.streams[f"run:{rid}"][0][1]["ts"] == "1765000000000"
    evs = await runlog.read(tid, rid)
    assert [e.ts for e in evs] == [datetime.fromtimestamp(1_765_000_000, UTC),
                                   datetime.fromtimestamp(1_765_000_002.5, UTC)]
    assert await runlog.flush_to_pg(tid, rid) == 2
    sql, params = pg.rows[0]
    assert "COALESCE(%s, now())" in sql and params[-1] == evs[0].ts and pg.rows[1][1][-1] == evs[1].ts


async def test_old_entries_without_ts_fall_back_to_flush_time(stores):
    v, pg = stores
    tid, rid = uuid4(), str(uuid4())
    v.streams[f"run:{rid}"] = [("1-0", {"type": "state", "data": json.dumps({"state": "running"})})]
    evs = await runlog.read(tid, rid)
    assert evs[0].ts is None
    await runlog.flush_to_pg(tid, rid)
    assert pg.rows[0][1][-1] is None  # COALESCE(NULL, now()) in SQL


async def test_append_terminal_direct_pg_path_sets_ts(stores):
    _v, pg = stores
    tid, rid = uuid4(), str(uuid4())
    # stream expired: the events live only in Postgres
    pg.stored = [{"seq": 1, "type": "state", "data": {"state": "running"}, "ts": datetime.now(UTC)}]
    before = datetime.now(UTC)
    assert await runlog.append_terminal(tid, rid, *runlog.terminal_event("failed", error="abandoned"))
    sql, params = pg.rows[-1]
    assert "ts" in sql and params[2] == 2 and isinstance(params[-1], datetime) and params[-1] >= before


def test_terminal_event_timing_is_additive():
    _t, data = runlog.terminal_event("completed", {"answer": "x"})
    assert "timing" not in data
    _t, data = runlog.terminal_event("completed", {"answer": "x"}, timing={"llm_calls": [], "finalize_ms": 3.0})
    assert data["timing"]["finalize_ms"] == 3.0


# ---------------------------------------------------------------- timing breakdown


def _ev(seq, type_, t0, at_ms, **data):
    return RunEvent(seq=seq, type=type_, data=data, ts=t0 + timedelta(milliseconds=at_ms))


def test_breakdown_from_synthetic_events():
    t0 = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    created = t0 - timedelta(milliseconds=500)
    stages = {"recall": 300.0, "acl_check": 20.0, "rerank": 1500.0, "excerpts": 900.0, "total": 2720.0}
    calls = [
        {"step": 1, "channel": "answer", "ms": 4000.0, "ttft_ms": 900.0, "model": "m", "stop_reason": "tool_use",
         "input_tokens": 1000, "output_tokens": 50, "cache_read_input_tokens": 800},
        {"step": 2, "channel": "answer", "ms": 20000.0, "model": "m", "stop_reason": "tool_use",
         "input_tokens": 3000, "output_tokens": 70},
        {"step": 3, "channel": "answer", "ms": 9000.0, "model": "m", "stop_reason": "end_turn",
         "input_tokens": 5000, "output_tokens": 600, "cache_creation_input_tokens": 100},
    ]
    evs = [
        _ev(1, "state", t0, 0, state="running"),
        _ev(2, "tool_call", t0, 4100, name="search", step=1),
        _ev(3, "tool_result", t0, 7000, name="search", step=1, sids=["S1", "S2"], duration_ms=2900.0, timing=stages),
        _ev(4, "tool_call", t0, 27100, name="extract", step=2),
        _ev(5, "tool_result", t0, 28000, name="extract", step=2, sids=["S1"], duration_ms=900.0),
        _ev(6, "tool_result", t0, 28100, name="list_documents", step=2, sids=[], duration_ms=100.0),
        _ev(7, "progress", t0, 28200, sources_read=2, step=2),
        _ev(8, "final", t0, 38000, status="completed", timing={"llm_calls": calls, "finalize_ms": 400.0}),
    ]
    b = timing.breakdown(list(reversed(evs)), created)
    assert b["total_ms"] == 38500.0 and b["has_emit_ts"]
    ph = b["phases"]
    assert ph["queue_ms"] == 500.0 and ph["plan_ms"] == 4000.0 and ph["llm_ms"] == 29000.0
    assert ph["search_ms"] == 2900.0 and ph["retrieval_ms"] == 320.0 and ph["rerank_ms"] == 2400.0
    assert ph["read_ms"] == 1000.0 and ph["verify_ms"] == 0.0 and ph["finalize_ms"] == 400.0
    assert ph["other_ms"] == pytest.approx(38500 - 500 - 4000 - 29000 - 2900 - 1000 - 400)
    assert [t["name"] for t in b["tools"]] == ["search", "extract", "list_documents"]
    assert b["tools"][0]["stages"] == stages and b["tools"][0]["results"] == 2
    assert b["tokens"] == {"input_tokens": 9000, "output_tokens": 720, "cache_read_input_tokens": 800,
                           "cache_creation_input_tokens": 100}
    assert b["llm_calls"][0]["ttft_ms"] == 900.0 and len(b["llm_calls"]) == 3


def test_breakdown_of_an_old_run_without_timestamps():
    evs = [RunEvent(seq=1, type="state", data={"state": "running"}),
           RunEvent(seq=2, type="final", data={"status": "completed"})]
    b = timing.breakdown(evs, datetime.now(UTC))
    assert b["total_ms"] is None and b["phases"]["other_ms"] is None and not b["has_emit_ts"]
    assert b["llm_calls"] == [] and b["tools"] == []


# ---------------------------------------------------------------- tool and LLM timing


async def test_tool_result_events_carry_duration_and_search_stages():
    from agentsearch.agent import tools as T
    from agentsearch.types import Principal, SearchResponse, SearchResult

    events = []

    async def search(p, req):
        return SearchResponse(results=[SearchResult(doc_id="a", doc_version=1, chunk_ids=["a#1#0"], title="A",
                                                    uri=None, excerpt="x", score=1.0)],
                              mode=req.mode, timings_ms={"recall": 1.0, "rerank": 2.0, "total": 3.0})

    async def principal(tid, uid):
        return Principal(tenant_id=tid, user_id=uid, email="u@x", principals=frozenset({"public"}))

    async def emit(run_id, t, d):
        events.append((t, d))
        return len(events)

    async def record(*a):
        pass

    deps = T.ToolDeps(search=search, principal=principal, emit=emit, record=record)
    ctx = {"run_id": "r", "tenant_id": str(uuid4()), "user_id": str(uuid4()), "tier": "base", "max_sources": 5}
    out = await T.execute_tool(ctx, {"id": "t1", "name": "search", "input": {"objective": "q"}}, [], {}, 1, deps)
    tr = next(d for t, d in events if t == "tool_result")
    assert tr["duration_ms"] >= 0 and tr["timing"] == {"recall": 1.0, "rerank": 2.0, "total": 3.0}
    assert out["summary"]["duration_ms"] == tr["duration_ms"]
    events.clear()
    await T.execute_tool(ctx, {"id": "t2", "name": "nope", "input": {}}, [], {}, 1, deps)
    assert events[-1][1]["error"] == "unknown_tool" and "duration_ms" in events[-1][1]


class _Gateway:
    """The fake provider's SSE stream behind a mock transport (as in tests/agent/test_loop.py)."""

    def __init__(self):
        self.requests = []

    def client(self, rid):
        import anthropic
        import httpx2

        from agentsearch.llm.providers import FakeProvider

        async def handler(req):
            body = json.loads(req.content)
            self.requests.append((dict(req.headers), body))
            fp = FakeProvider()
            msg = fp._message(body)
            chunks = [f"event: {n}\ndata: {json.dumps(d)}\n\n" async for n, d in fp._events(msg)]
            return httpx2.Response(200, headers={"content-type": "text/event-stream"},
                                   content="".join(chunks).encode())

        return anthropic.AsyncAnthropic(base_url="http://gw", api_key="k", max_retries=0,
                                        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)))


def _llm_gateway():
    return _Gateway()


async def test_llm_step_returns_timing():
    from agentsearch.agent import loop

    gw = _llm_gateway()

    async def emit(*a):
        return 0

    async def no_ws(p):
        return ""

    out = await loop.run_step({"run_id": "r", "reservation_id": "res", "tier": "lite", "step": 3,
                               "messages": [{"role": "user", "content": "hello"}]},
                              client_factory=gw.client, emit=emit, workspace=no_ws)
    t = out["timing"]
    assert t["step"] == 3 and t["ms"] >= t["request_ms"] >= 0 and t["attempts"] == 1
    assert t["model"] and t["stop_reason"] == out["stop_reason"] and t["max_tokens"] == 16000
    assert t["input_tokens"] == out["usage"].get("input_tokens")


# ---------------------------------------------------------------- tracing


@pytest.fixture
def no_tracing(monkeypatch):
    tracing.shutdown()
    for k in ("OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "OTEL_SDK_DISABLED",
              "AS_OTEL_EXPORTER_OTLP_ENDPOINT"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(tracing, "endpoint", lambda: None)
    yield
    tracing.shutdown()


def test_tracing_off_by_default_is_a_noop(no_tracing):
    tracing.setup("t")
    assert not tracing.enabled()
    with tracing.span("x", "client", a=1) as s:
        s.set_attribute("k", "v")
        s.record_exception(ValueError("e"))
    assert s is tracing.NOOP_SPAN
    with pytest.raises(KeyError), tracing.span("x"):
        raise KeyError("passes through")


def test_endpoint_resolution(monkeypatch):
    from agentsearch.config import settings
    monkeypatch.setattr(settings(), "otel_exporter_otlp_endpoint", None)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", raising=False)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector:4318")
    assert tracing.endpoint() == "http://collector:4318"
    assert tracing._traces_url("http://collector:4318") == "http://collector:4318/v1/traces"
    monkeypatch.setattr(settings(), "otel_exporter_otlp_endpoint", "http://as:4318/")
    assert tracing.endpoint() == "http://as:4318/"
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    assert tracing.endpoint() is None


def test_tracing_without_packages_degrades(no_tracing, monkeypatch):
    real_import = builtins.__import__

    def fake_import(name, *a, **kw):
        if name.startswith("opentelemetry"):
            raise ImportError(f"No module named {name!r}")
        return real_import(name, *a, **kw)

    monkeypatch.setattr(tracing, "endpoint", lambda: "http://collector:4318")
    monkeypatch.setattr(builtins, "__import__", fake_import)
    tracing.setup("t")  # must not raise
    assert not tracing.enabled()
    with tracing.span("x") as s:
        s.set_attribute("k", 1)


@pytest.fixture
def exporter(no_tracing):
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    exp = InMemorySpanExporter()
    tracing.setup("test", exporter=exp)
    yield exp
    tracing.shutdown()


def test_span_records_attributes_and_errors(exporter):
    with tracing.span("outer", "server", **{"http.request.method": "GET", "none": None}) as s:
        s.set_attribute("list", ["a", "b"])
        with tracing.span("inner", "client"):
            pass
    with pytest.raises(ValueError), tracing.span("boom"):
        raise ValueError("bad")
    spans = {sp.name: sp for sp in exporter.get_finished_spans()}
    assert spans["inner"].parent.span_id == spans["outer"].context.span_id
    assert spans["outer"].attributes["http.request.method"] == "GET" and "none" not in spans["outer"].attributes
    assert tuple(spans["outer"].attributes["list"]) == ("a", "b")
    assert spans["boom"].status.status_code.name == "ERROR" and spans["boom"].events[0].name == "exception"
    assert spans["outer"].resource.attributes["service.name"] == "test"


async def test_llm_step_span_uses_genai_attributes(exporter):
    from agentsearch.agent import loop

    gw = _llm_gateway()

    async def emit(*a):
        return 0

    async def no_ws(p):
        return ""

    await loop.run_step({"run_id": "r", "reservation_id": "res", "tier": "lite", "step": 1, "model": "mx",
                         "messages": [{"role": "user", "content": "hello"}]},
                        client_factory=gw.client, emit=emit, workspace=no_ws)
    sp = exporter.get_finished_spans()[-1]
    a = sp.attributes
    assert sp.name == "chat mx" and sp.kind.name == "CLIENT"
    assert a["gen_ai.operation.name"] == "chat" and a["gen_ai.request.model"] == "mx"
    assert a["gen_ai.request.max_tokens"] == 16000 and "gen_ai.usage.output_tokens" in a
    assert "gen_ai.response.model" in a
    assert "traceparent" in {k.lower() for k in gw.requests[0][0]}  # the gateway joins the trace


async def test_http_middleware_creates_server_spans(exporter):
    import httpx
    from fastapi import FastAPI

    app = FastAPI()
    app.add_middleware(tracing.ASGITracingMiddleware)

    @app.get("/v1/things/{tid}")
    async def thing(tid: str):
        return {"tid": tid}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        assert (await c.get("/v1/things/7")).status_code == 200
    sp = exporter.get_finished_spans()[-1]
    a = sp.attributes
    assert sp.kind.name == "SERVER" and sp.name == "GET /v1/things/{tid}"
    assert a["http.request.method"] == "GET" and a["http.route"] == "/v1/things/{tid}"
    assert a["http.response.status_code"] == 200 and a["url.path"] == "/v1/things/7"
