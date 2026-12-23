"""Acceptance: the whole system as deployed (gateway, api, worker, projector running as processes),
driven only through HTTP plus the bootstrap CLI and direct SQL checks. Run: `make dev` then
`uv run pytest tests/e2e -q`. Skips when the API is not up."""
import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
import psycopg
import pytest

from agentsearch import db
from agentsearch.config import settings

API = f"http://localhost:{settings().api_port}"
pytestmark = [pytest.mark.e2e, pytest.mark.live_llm]  # runs against `make dev` (may use the real model)


@pytest.fixture(scope="module", autouse=True)
def _api_up():
    try:
        httpx.get(f"{API}/healthz", timeout=2).raise_for_status()
    except Exception:
        pytest.skip("API not running (make dev)")


def client(key: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=API, headers={"Authorization": f"Bearer {key}"}, timeout=60)


async def wait_for(pred, timeout=30.0, every=0.3):
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        v = await pred()
        if v:
            return v
        await asyncio.sleep(every)
    raise AssertionError("timed out waiting for condition")


async def search_titles(c: httpx.AsyncClient, objective: str) -> set[str]:
    r = await c.post("/v1/search", json={"objective": objective, "mode": "balanced"})
    assert r.status_code == 200, r.text
    return {x["title"] for x in r.json()["results"]}


async def sync_and_wait(c: httpx.AsyncClient, cid: str) -> None:
    prior = {x["id"] for x in (await c.get(f"/v1/connectors/{cid}/runs")).json()["runs"]}
    r = await c.post(f"/v1/connectors/{cid}/sync")
    assert r.status_code == 202, r.text

    async def done():
        runs = [x for x in (await c.get(f"/v1/connectors/{cid}/runs")).json()["runs"] if x["id"] not in prior]
        return runs and runs[0]["status"] in ("completed", "failed") and runs[0]

    run = await wait_for(done, 60)
    assert run["status"] == "completed", run


async def projector_caught_up(tid: str) -> bool:
    async with db.system_conn() as conn:
        r = await (await conn.execute(
            "SELECT count(*) AS n FROM outbox WHERE tenant_id = %s AND processed_at IS NULL", (tid,))).fetchone()
    return r["n"] == 0


async def read_sse(c: httpx.AsyncClient, run_id: str, last_id: int | None = None, stop_after: int | None = None):
    """Read run events; returns list of (seq, type, data). Stops at final/error or after stop_after events."""
    headers = {"Last-Event-ID": str(last_id)} if last_id is not None else {}
    out = []
    async with c.stream("GET", f"/v1/runs/{run_id}/events", headers=headers, timeout=120) as r:
        assert r.status_code == 200
        ev: dict = {}
        async for line in r.aiter_lines():
            if line.startswith("id:"):
                ev["id"] = int(line[3:].strip())
            elif line.startswith("event:"):
                ev["type"] = line[6:].strip()
            elif line.startswith("data:"):
                ev["data"] = json.loads(line[5:].strip())
            elif line == "" and "id" in ev:
                typ = ev.get("type") or ev.get("data", {}).get("type")
                out.append((ev["id"], typ, ev.get("data")))
                ev = {}
                if typ in ("final", "error") or (stop_after and len(out) >= stop_after):
                    break
    return out


class _Hook(BaseHTTPRequestHandler):
    got: list = []

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("content-length", 0)))
        _Hook.got.append(json.loads(body))
        self.send_response(200)
        self.end_headers()

    def log_message(self, *a):
        pass


async def test_acceptance(tenant_factory, tmp_path):
    # 1. two tenants; tenant A has an eng user and a non-eng user; files connector over two docs
    a_eng = await tenant_factory("eng@a.test", ["eng"])
    tenant_a = a_eng["tenant"]
    a_out = await tenant_factory("sales@a.test", [], tenant=tenant_a)
    b = await tenant_factory("eng@b.test", ["eng"])
    tid = a_eng["tenant_id"]

    (tmp_path / "handbook.md").write_text("# Travel handbook\n\nEmployees book travel through the portal. "
                                          "The per diem for meals is 75 dollars.")
    (tmp_path / "eng").mkdir()
    (tmp_path / "eng" / ".acl.json").write_text(json.dumps({"principals": ["group:eng"]}))
    (tmp_path / "eng" / "roadmap.md").write_text("# Project Kestrel roadmap\n\nProject Kestrel ships the "
                                                 "vector cache in March. The Kestrel launch owner is Dana.")

    async with db.system_conn() as conn:  # the operator approves the test directory
        await conn.execute("UPDATE tenant SET allowed_file_roots = %s WHERE id = %s", ([str(tmp_path)], tid))

    async with client(a_eng["api_key"]) as ce, client(a_out["api_key"]) as co, client(b["api_key"]) as cb:
        r = await ce.post("/v1/connectors", json={"kind": "files", "name": "docs", "config": {"root": str(tmp_path)}})
        assert r.status_code == 201, r.text
        cid = r.json()["id"]

        # 2. sync; within 10s after sync, eng sees both, non-eng sees only the public doc
        t0 = time.monotonic()
        await sync_and_wait(ce, cid)
        await wait_for(lambda: projector_caught_up(tid), 10)
        both = await wait_for(lambda: _titles_if(ce, "Kestrel roadmap and travel per diem", 2), 10)
        assert {"Travel handbook", "Project Kestrel roadmap"} <= both
        assert time.monotonic() - t0 < 60
        assert "Project Kestrel roadmap" not in await search_titles(co, "Kestrel roadmap and travel per diem")
        assert "Travel handbook" in await search_titles(co, "travel per diem")

        # 3. tenant isolation: B sees nothing of A; app role without tenant sees 0 rows
        assert await search_titles(cb, "Kestrel roadmap travel per diem") == set()
        async with await psycopg.AsyncConnection.connect(settings().database_url) as raw:
            n = await (await raw.execute("SELECT count(*) FROM document")).fetchone()
            assert n[0] == 0

        # 5. chat: stream, disconnect, resume with Last-Event-ID: no gaps, no duplicates; basis cites docs
        s = (await ce.post("/v1/chat/sessions", json={"title": "kestrel"})).json()
        r = await ce.post(f"/v1/chat/sessions/{s['id']}/messages",
                          json={"message": "When does Project Kestrel ship the vector cache?", "tier": "lite"})
        assert r.status_code == 202, r.text
        chat_run = r.json()["run_id"]
        first = await read_sse(ce, chat_run, stop_after=3)
        rest = await read_sse(ce, chat_run, last_id=first[-1][0])
        seqs = [e[0] for e in first + rest]
        assert seqs == list(range(seqs[0], seqs[0] + len(seqs))), seqs  # contiguous, no duplicates
        assert rest[-1][1] == "final"
        full = await read_sse(ce, chat_run, last_id=0)
        assert [e[0] for e in full] == list(range(1, len(full) + 1))
        run = (await ce.get(f"/v1/runs/{chat_run}")).json()
        assert run["status"] == "completed", run
        cited = {c["doc_id"] for fb in run["basis"].values() for c in fb["citations"]}
        assert any(d.endswith("roadmap.md") for d in cited), run["basis"]

        # 9. provenance: run_retrieval names doc versions; versions kept
        async with db.tenant_conn(tid) as conn:
            rr = await (await conn.execute(
                "SELECT DISTINCT role, doc_id, doc_version FROM run_retrieval WHERE run_id = %s", (chat_run,)
            )).fetchall()
        assert {x["role"] for x in rr} >= {"candidate", "cited"} and all(x["doc_version"] >= 1 for x in rr)

        # 4. revocation through Postgres before any resync: the index still has the old ACL
        async with db.system_conn() as conn:
            await conn.execute("DELETE FROM group_membership WHERE tenant_id = %s AND user_email = 'eng@a.test'",
                               (tid,))
        # group removal applies at once: principals are expanded from Postgres on every request
        assert "Project Kestrel roadmap" not in await search_titles(ce, "Kestrel roadmap vector cache")

        # 4b. document-level revocation while the projector lags: Postgres no longer grants the doc, the
        # index still does (outbox rows suppressed to simulate lag). The query-time check must drop it.
        async with db.system_conn() as conn:
            async with conn.transaction():
                await conn.execute("UPDATE document_acl SET principal = 'group:finance' WHERE tenant_id = %s "
                                   "AND doc_id LIKE %s", (tid, "%handbook.md"))
                await conn.execute("SET CONSTRAINTS ALL IMMEDIATE")  # fire the deferred acl_set trigger now
                await conn.execute("UPDATE outbox SET processed_at = now() WHERE tenant_id = %s "
                                   "AND processed_at IS NULL", (tid,))
        r = await co.post("/v1/search", json={"objective": "travel per diem portal"})
        assert "Travel handbook" not in {x["title"] for x in r.json()["results"]}
        assert r.json()["stats"].get("acl_dropped", 0) >= 1, r.json()["stats"]
        async with db.system_conn() as conn:
            await conn.execute("UPDATE document_acl SET principal = 'public' WHERE tenant_id = %s "
                               "AND doc_id LIKE %s", (tid, "%handbook.md"))

        # 6. read-time redaction of the earlier answer
        run = (await ce.get(f"/v1/runs/{chat_run}")).json()
        assert run["redaction"]["redacted_fields"], run["redaction"]
        assert "March" not in json.dumps(run["output"]) and "March" not in json.dumps(run["basis"])
        sess = (await ce.get(f"/v1/chat/sessions/{s['id']}")).json()
        assert "March" not in json.dumps(sess)

        # 6b. source-side revocation + resync also converges the index; versions are kept
        (tmp_path / "eng" / ".acl.json").write_text(json.dumps({"principals": ["group:platform"]}))
        await sync_and_wait(ce, cid)
        async with db.tenant_conn(tid) as conn:
            vers = await (await conn.execute(
                "SELECT count(*) AS n FROM document_version WHERE doc_id LIKE %s", ("%roadmap.md",))).fetchone()
        assert vers["n"] >= 2

        # 8. monitor: matching file -> monitor_event -> webhook delivered
        srv = HTTPServer(("127.0.0.1", 0), _Hook)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        hook = f"http://127.0.0.1:{srv.server_port}/hook"
        r = await co.post("/v1/monitors", json={"query": "quarterly revenue", "webhook_url": hook})
        assert r.status_code == 201, r.text
        mon = r.json()["id"]
        (tmp_path / "q3.md").write_text("# Q3 results\n\nQuarterly revenue grew 14 percent.")
        await sync_and_wait(ce, cid)
        evs = await wait_for(lambda: _events_if(co, mon), 20)
        assert evs[0]["doc_id"].endswith("q3.md")
        await wait_for(lambda: _async_true(any(g["monitor_id"] == mon for g in _Hook.got)), 20)
        srv.shutdown()

        # 7. budget: user limit below the lite tier -> 402 budget_exhausted up front, spend unchanged
        async with db.system_conn() as conn:
            await conn.execute(
                """INSERT INTO budget (tenant_id, scope, period, limit_usd)
                   VALUES (%s, %s, to_char(now() at time zone 'utc', 'YYYY-MM'), 0.01)""",
                (tid, f"user:{a_out['user_id']}"))
        before = (await co.get("/v1/budget")).json()
        r = await co.post("/v1/research", json={"input": "per diem?", "output_schema": {
            "type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]}, "tier": "lite"})
        assert r.status_code == 402, r.text  # refused up front: no run is started
        assert r.json()["error"]["code"] == "budget_exhausted" and r.json()["error"]["details"]["required_usd"] == 0.05
        assert (await co.get("/v1/budget")).json()["affordable_tiers"] == []
        after = (await co.get("/v1/budget")).json()
        assert _spent(before) == _spent(after)


async def _titles_if(c, objective, n):
    t = await search_titles(c, objective)
    return t if len(t) >= n else None


async def _events_if(c, mon):
    evs = (await c.get(f"/v1/monitors/{mon}/events")).json()["events"]
    return evs or None


async def _async_true(v):
    return v


async def _run_if_done(c, rid):
    run = (await c.get(f"/v1/runs/{rid}")).json()
    return run if run["status"] in ("completed", "failed", "cancelled") else None


def _spent(b) -> float:
    return sum(float(s.get("spent_usd") or 0) for s in b["scopes"])
