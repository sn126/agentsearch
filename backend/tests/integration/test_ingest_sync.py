"""Connector sync tasks end to end against the task substrate, Postgres and TEI."""
import json
import uuid

import httpx
import pytest
from support import allow_file_roots, wait_task, workers

from agentsearch import db
from agentsearch.api.app import create_app
from agentsearch.tasks import schedules
from agentsearch.workflows import connector_sync as cs

pytestmark = pytest.mark.integration


async def make_connector(tenant_id, root, approve=None) -> str:
    """Insert a files connector directly. `approve` is the directory the operator approves (default: root)."""
    cid = str(uuid.uuid4())
    await allow_file_roots(tenant_id, approve or root)
    async with db.tenant_conn(tenant_id) as conn:
        await conn.execute(
            "INSERT INTO connector (id, tenant_id, kind, name, config) VALUES (%s, %s, 'files', 'f', %s::jsonb)",
            (cid, tenant_id, json.dumps({"root": str(root)})))
    return cid


async def sync(client, tenant_id, cid) -> dict:
    return (await wait_task(await cs.start_sync(tenant_id, cid)))["result"]


async def q(tenant_id, sql, *args):
    async with db.tenant_conn(tenant_id) as conn:
        return await (await conn.execute(sql, args)).fetchall()


async def test_full_lifecycle(tenant_factory, tmp_path):
    t = await tenant_factory()
    tid = t["tenant_id"]
    (tmp_path / "pub.md").write_text("# Public doc\n\nQuarterly revenue grew twelve percent.")
    (tmp_path / "eng").mkdir()
    (tmp_path / "eng" / ".acl.json").write_text(json.dumps({"principals": ["group:eng"]}))
    (tmp_path / "eng" / "secret.txt").write_text("Engineering roadmap " * 400)
    cid = await make_connector(tid, tmp_path)

    async with workers() as client:
        res = await sync(client, tid, cid)
        assert res["status"] == "completed" and res["upserted"] == 2

        docs = {r["source_id"]: r for r in await q(tid, "SELECT * FROM document")}
        assert set(docs) == {"pub.md", "eng/secret.txt"}
        pub, sec = docs["pub.md"], docs["eng/secret.txt"]
        assert pub["id"] == f"{cid}:pub.md" and pub["version"] == 1 and pub["title"] == "Public doc"
        acl = await q(tid, "SELECT doc_id, principal FROM document_acl ORDER BY 1, 2")
        assert {(r["doc_id"], r["principal"]) for r in acl} == {(pub["id"], "public"), (sec["id"], "group:eng")}
        chunks = await q(tid, "SELECT doc_id, chunk_id, doc_version, embedding FROM chunk")
        sec_chunks = [c for c in chunks if c["doc_id"] == sec["id"]]
        assert len(sec_chunks) >= 2 and all(len(c["embedding"]) == 384 for c in chunks)
        assert sec_chunks[0]["chunk_id"].startswith(f"{sec['id']}#1#")
        # text in Postgres; no raw copy in the object store by default
        assert pub["raw_ref"] is None
        assert "Quarterly revenue" in (await q(tid, "SELECT text FROM document_version WHERE doc_id = %s",
                                                pub["id"]))[0]["text"]
        assert (await q(tid, "SELECT count(*) AS n FROM outbox WHERE doc_id = %s", pub["id"]))[0]["n"] >= 3
        run = (await q(tid, "SELECT * FROM sync_run"))[0]
        assert run["status"] == "completed" and run["docs_upserted"] == 2 and run["finished_at"]
        assert (await q(tid, "SELECT checkpoint FROM connector"))[0]["checkpoint"]["mtime_ns"]

        # unchanged resync: nothing new
        res = await sync(client, tid, cid)
        assert res["upserted"] == 0
        assert {r["version"] for r in await q(tid, "SELECT version FROM document")} == {1}

        # ACL-only change -> new version, new ACL, old version retained
        (tmp_path / "eng" / ".acl.json").write_text(json.dumps({"principals": ["group:ops"]}))
        res = await sync(client, tid, cid)
        assert res["upserted"] == 1
        sec2 = (await q(tid, "SELECT * FROM document WHERE source_id = 'eng/secret.txt'"))[0]
        assert sec2["version"] == 2
        assert [r["principal"] for r in await q(tid, "SELECT principal FROM document_acl WHERE doc_id = %s", sec["id"])] == ["group:ops"]
        assert [r["version"] for r in await q(tid, "SELECT version FROM document_version WHERE doc_id = %s ORDER BY 1", sec["id"])] == [1, 2]
        assert {c["doc_version"] for c in await q(tid, "SELECT doc_version FROM chunk WHERE doc_id = %s", sec["id"])} == {2}

        # delete
        (tmp_path / "pub.md").unlink()
        res = await sync(client, tid, cid)
        assert res["deleted"] == 1
        d = (await q(tid, "SELECT deleted FROM document WHERE id = %s", pub["id"]))[0]
        assert d["deleted"] is True
        assert await q(tid, "SELECT 1 FROM document_acl WHERE doc_id = %s", pub["id"]) == []

        # tenant isolation sanity: another tenant sees nothing
        other = await tenant_factory(email="b@b.test")
        assert await q(other["tenant_id"], "SELECT 1 FROM document") == []


async def test_already_running_and_unknown(tenant_factory, tmp_path):
    t = await tenant_factory()
    cid = await make_connector(t["tenant_id"], tmp_path)
    tid = await cs.start_sync(t["tenant_id"], cid)  # no worker: the first sync stays queued
    with pytest.raises(cs.SyncAlreadyRunning):
        await cs.start_sync(t["tenant_id"], cid)
    async with db.system_conn() as conn:  # take it out of the queue again
        await conn.execute("UPDATE task SET state = 'cancelled' WHERE id = %s", (tid,))
    with pytest.raises(cs.ConnectorNotFound):
        await cs.start_sync(t["tenant_id"], str(uuid.uuid4()))


async def test_many_batches_and_failure(tenant_factory, tmp_path, monkeypatch, exclusive_infra):
    t = await tenant_factory()
    tid = t["tenant_id"]
    monkeypatch.setattr(cs, "MAX_RECORDS", 1)
    for i in range(23):
        (tmp_path / f"d{i:02}.txt").write_text(f"document number {i} about topic {i}")
    cid = await make_connector(tid, tmp_path)
    async with workers() as client:
        res = await sync(client, tid, cid)
        assert res["status"] == "completed" and res["upserted"] == 23
        assert (await q(tid, "SELECT count(*) AS n FROM document"))[0]["n"] == 23
        async with db.system_conn() as conn:  # one task, one attempt, its checkpoint after the last batch
            t_ = await (await conn.execute("SELECT * FROM task WHERE singleton_key = %s", (cs.workflow_id_for(cid),))
                        ).fetchone()
        assert t_["state"] == "completed" and t_["attempts"] == 1 and t_["checkpoint"]["batches"] >= 23

        bad = await make_connector(tid, tmp_path / "missing", approve=tmp_path)
        res = await sync(client, tid, bad)
        assert res["status"] == "failed"
        run = (await q(tid, "SELECT * FROM sync_run WHERE connector_id = %s", bad))[0]
        assert run["status"] == "failed" and "root_not_allowed" in json.dumps(run["errors"])


async def test_api_flow(tenant_factory, tmp_path):
    t = await tenant_factory()
    (tmp_path / "x.md").write_text("# X\nhello api")
    h = {"Authorization": f"Bearer {t['api_key']}"}
    await allow_file_roots(t["tenant_id"], tmp_path)
    app = create_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", headers=h) as api:
        r = await api.post("/v1/connectors", json={"kind": "files", "name": "n", "config": {"root": "/nonexistent"}})
        assert r.status_code == 400
        r = await api.post("/v1/connectors", json={"kind": "files", "name": "n", "config": {"root": str(tmp_path)},
                                                   "schedule_cron": "0 3 * * *"})
        assert r.status_code == 201, r.text
        cid = r.json()["id"]
        assert [c["id"] for c in (await api.get("/v1/connectors")).json()["connectors"]] == [cid]
        async with db.tenant_conn(t["tenant_id"]) as conn:
            sch = await schedules.get(conn, cs.schedule_id_for(cid))
        assert sch["cron"] == "0 3 * * *" and sch["kind"] == "sync" and not sch["paused"]
        assert sch["next_fire_at"].hour == 3 and sch["next_fire_at"].minute == 0
        listed = (await api.get("/v1/connectors")).json()["connectors"][0]
        assert listed["next_run_at"].startswith(sch["next_fire_at"].strftime("%Y-%m-%dT%H:%M"))
        assert (await api.post(f"/v1/connectors/{uuid.uuid4()}/sync")).status_code == 404
        # no worker yet: first sync stays running -> second is 409
        r1 = await api.post(f"/v1/connectors/{cid}/sync")
        assert r1.status_code == 202
        assert (await api.post(f"/v1/connectors/{cid}/sync")).status_code == 409
        async with workers():
            await wait_task(r1.json()["workflow_id"])
        runs = (await api.get(f"/v1/connectors/{cid}/runs")).json()["runs"]
        assert runs[0]["status"] == "completed" and runs[0]["docs_upserted"] == 1
        # tenant isolation on the API
        o = await tenant_factory(email="o@o.test")
        oh = {"Authorization": f"Bearer {o['api_key']}"}
        assert (await api.get("/v1/connectors", headers=oh)).json()["connectors"] == []
        assert (await api.post(f"/v1/connectors/{cid}/sync", headers=oh)).status_code == 404
        # deleting the connector removes its schedule
        assert (await api.delete(f"/v1/connectors/{cid}")).status_code == 204
        async with db.tenant_conn(t["tenant_id"]) as conn:
            assert await schedules.get(conn, cs.schedule_id_for(cid)) is None


async def test_scheduled_trigger_never_overlaps_a_running_sync(tenant_factory, tmp_path):
    """Scheduled and manual syncs share one singleton key, so they cannot race on the checkpoint: a fire while a
    sync is queued or running is skipped."""
    t = await tenant_factory()
    tid = t["tenant_id"]
    (tmp_path / "a.md").write_text("# A\nalpha")
    cid = await make_connector(tid, tmp_path)
    await cs.set_schedule(tid, cid, "*/5 * * * *")

    async def fire():
        async with db.system_conn() as conn:  # make it due now
            await conn.execute("UPDATE task_schedule SET next_fire_at = now() - interval '1 second' WHERE id = %s",
                               (cs.schedule_id_for(cid),))
        from agentsearch.workflows.worker import build_worker
        w = build_worker()
        return [f for f in await schedules.fire_due(w.task_opts) if f["schedule_id"] == cs.schedule_id_for(cid)]

    manual = await cs.start_sync(tid, cid)  # no worker yet: stays queued
    f = await fire()
    assert len(f) == 1 and f[0]["skipped"] and f[0]["task_id"] is None
    async with workers():
        await wait_task(manual)
        # with no sync running, the fire enqueues the connector's one sync task
        f = await fire()
        assert len(f) == 1 and not f[0]["skipped"]
        done = await wait_task(f[0]["task_id"])
        assert done["state"] == "completed" and done["singleton_key"] == cs.workflow_id_for(cid)
    async with db.tenant_conn(tid) as conn:
        n = await (await conn.execute("SELECT count(*) AS n FROM sync_run")).fetchone()
        sch = await schedules.get(conn, cs.schedule_id_for(cid))
    assert n["n"] == 2 and sch["next_fire_at"] > sch["last_fired_at"]
