import asyncio

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from projector_support import drain, new_connector, put_doc

from agentsearch import db
from agentsearch.api.app import create_app
from agentsearch.projector.delivery import deliver_once

pytestmark = pytest.mark.integration


class Receiver:
    def __init__(self):
        self.got: list[dict] = []
        self.fail = 0
        app = FastAPI()

        @app.post("/hook")
        async def hook(req: Request):
            if self.fail > 0:
                self.fail -= 1
                return __import__("fastapi").Response(status_code=500)
            self.got.append(await req.json())
            return {}

        self.server = uvicorn.Server(uvicorn.Config(app, port=0, log_level="warning"))

    async def start(self):
        self.task = asyncio.create_task(self.server.serve())
        while not self.server.started:
            await asyncio.sleep(0.05)
        port = self.server.servers[0].sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{port}/hook"

    async def stop(self):
        self.server.should_exit = True
        await self.task


@pytest.fixture
async def receiver():
    r = Receiver()
    await r.start()
    yield r
    await r.stop()


async def _client(key):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://t",
                             headers={"Authorization": f"Bearer {key}"})


async def _events(tid):
    async with db.tenant_conn(tid) as conn:
        return await (await conn.execute("SELECT * FROM monitor_event ORDER BY created_at")).fetchall()


async def test_percolation_only_for_readers_and_webhook_retry(tenant_factory, receiver):
    t = await tenant_factory("eng@acme.test", ["eng"])
    tid = t["tenant_id"]
    async with db.system_conn() as conn:  # a second user, not in eng
        await conn.execute("INSERT INTO app_user (tenant_id, email) VALUES (%s, 'out@acme.test')", (tid,))
    cid = await new_connector(tid)
    async with await _client(t["api_key"]) as c:
        r = await c.post("/v1/monitors", json={"query": "quarterly revenue", "webhook_url": receiver.url})
        assert r.status_code == 201, r.text
        mon = r.json()["id"]
        assert len((await c.get("/v1/monitors")).json()["monitors"]) == 1

        # restricted doc the eng user can read -> event
        d1 = await put_doc(tid, cid, "q.md", "Quarterly revenue report", ["Quarterly revenue grew 12%"],
                           ["group:eng"], first=True)
        # unrelated doc -> none
        await put_doc(tid, cid, "n.md", "Lunch menu", ["pasta"], ["public"], first=True)
        # matching doc readable only by someone else -> none
        await put_doc(tid, cid, "s.md", "Secret", ["quarterly revenue forecast"], ["user:other@acme.test"],
                      first=True)
        await drain(tid)
        evs = await _events(tid)
        assert [(str(e["monitor_id"]), e["doc_id"], e["doc_version"]) for e in evs] == [(mon, d1, 1)]
        api_evs = (await c.get(f"/v1/monitors/{mon}/events")).json()["events"]
        assert len(api_evs) == 1

        # re-projection of same version creates no duplicate
        async with db.system_conn() as conn:
            await conn.execute("UPDATE outbox SET processed_at = NULL WHERE tenant_id = %s", (tid,))
        await drain(tid)
        assert len(await _events(tid)) == 1
        async with db.system_conn() as conn:  # the match is in the access log, once
            logs = await (await conn.execute(
                "SELECT doc_ids, query, actor_kind FROM access_log WHERE tenant_id = %s AND action = 'monitor_match'",
                (tid,))).fetchall()
        assert logs == [{"doc_ids": [d1], "query": "quarterly revenue", "actor_kind": "human"}]

        # webhook: first attempt fails (500), retry succeeds after backoff
        receiver.fail = 1
        assert await deliver_once(tid) == 1
        ev = (await _events(tid))[0]
        assert ev["delivered_at"] is None and ev["attempts"] == 1 and "500" in ev["last_error"]
        assert await deliver_once(tid) == 0  # backoff not elapsed
        async with db.system_conn() as conn:
            await conn.execute("UPDATE monitor_event SET last_attempt_at = now() - interval '1 hour'")
        assert await deliver_once(tid) == 1
        ev = (await _events(tid))[0]
        assert ev["delivered_at"] is not None and ev["attempts"] == 2
        assert len(receiver.got) == 1
        assert set(receiver.got[0]) == {"monitor_id", "doc_id", "doc_version", "title", "created_at"}
        assert receiver.got[0]["title"] == "Quarterly revenue report"

        assert (await c.delete(f"/v1/monitors/{mon}")).status_code == 204
        assert (await c.get("/v1/monitors")).json()["monitors"] == []


async def test_max_attempts(tenant_factory, receiver):
    t = await tenant_factory()
    tid = t["tenant_id"]
    cid = await new_connector(tid)
    async with await _client(t["api_key"]) as c:
        await c.post("/v1/monitors", json={"query": "zebra", "webhook_url": receiver.url})
    await put_doc(tid, cid, "z.md", "Zebra", ["zebra herd"], ["public"], first=True)
    await drain(tid)
    receiver.fail = 100
    for _ in range(7):
        async with db.system_conn() as conn:
            await conn.execute("UPDATE monitor_event SET last_attempt_at = now() - interval '1 day'")
        await deliver_once(tid)
    ev = (await _events(tid))[0]
    assert ev["attempts"] == 5 and ev["delivered_at"] is None


async def test_admin_health(tenant_factory):
    t = await tenant_factory()
    async with await _client(t["api_key"]) as c:
        r = await c.get("/v1/admin/health")
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["outbox_pending"] == 0 and j["opensearch_status"] in ("green", "yellow")
    assert j["tei_embed"] == "ok" and j["projector_lag_seconds"] is not None


async def test_percolation_survives_crash_after_index_commit(tenant_factory):
    """A crash between the index commit and percolation must not lose monitor events."""
    from agentsearch.projector import loop

    t = await tenant_factory("eng@acme.test", ["eng"])
    tid = t["tenant_id"]
    cid = await new_connector(tid)
    async with await _client(t["api_key"]) as c:
        r = await c.post("/v1/monitors", json={"query": "quarterly revenue"})
        assert r.status_code == 201, r.text

    real = loop.percolate_pending

    async def crash(*_a, **_k):
        raise RuntimeError("simulated crash after commit")

    loop.percolate_pending = crash
    try:
        d1 = await put_doc(tid, cid, "q.md", "Quarterly revenue", ["Quarterly revenue grew"], ["public"],
                           first=True)
        with pytest.raises(RuntimeError):
            await loop.run_once(tenant_id=tid)
    finally:
        loop.percolate_pending = real
    assert await _events(tid) == []  # index committed, percolation never ran
    assert await loop.percolate_pending(tid) == 1  # next pass finds the pending version
    assert [e["doc_id"] for e in await _events(tid)] == [d1]
    assert await loop.percolate_pending(tid) == 0
