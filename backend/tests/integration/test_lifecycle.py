"""Data lifecycle: purge registry coverage, the erasure gate (document and user), tombstones,
resumability, receipts, retention and raw copies.

The gate: a document (and a user) is spread over every store the product has: ingest through a real files sync with
raw copies on (object-store text blobs and staged batches), both chunk index backends (Postgres and OpenSearch),
a monitor match with its audit row, searches and a chat run that retrieves and cites it (run events in Valkey and
Postgres, run_retrieval, the run task's checkpoint). A unique canary string is in its file name, title and text.
After the request and the SLA (lifecycle clock advanced 24 h), a blind raw scan of every table, every Valkey key,
every OpenSearch index and the whole object store finds the canary nowhere, and every registered store's verify
query returns 0.
"""
import asyncio
import json
import uuid

import httpx
import pytest
from support import allow_file_roots, workers

from agentsearch import audit, db, lifecycle, objstore
from agentsearch.config import settings
from agentsearch.lifecycle import pipeline, registry, retention, scan
from agentsearch.projector import run_once
from agentsearch.tasks import queue
from agentsearch.workflows import connector_sync as cs

from .test_agent_runs import stack, wait_run  # noqa: F401 - fixtures

pytestmark = pytest.mark.integration


# ---------------------------------------------------------------- registry coverage (schema introspection)


async def test_every_table_with_document_or_user_columns_is_registered():
    """A new table holding document- or user-derived rows must register a purge handler (or be exempted with a
    reason in registry.EXEMPT): this fails the suite otherwise."""
    async with db.system_conn() as conn:
        cols = await (await conn.execute(
            "SELECT c.table_name AS t, c.column_name AS c FROM information_schema.columns c "
            "JOIN information_schema.tables t ON t.table_name = c.table_name AND t.table_schema = c.table_schema "
            "WHERE c.table_schema = 'public' AND t.table_type = 'BASE TABLE'")).fetchall()
    doc_tables = {r["t"] for r in cols if r["c"] in registry.DOC_COLUMNS}
    user_tables = {r["t"] for r in cols if r["c"] in registry.USER_COLUMNS}
    cov = registry.covered_tables()
    missing_doc = sorted(doc_tables - cov["document"] - set(registry.EXEMPT))
    missing_user = sorted(user_tables - cov["user"] - set(registry.EXEMPT))
    assert not missing_doc, f"tables with document columns but no registered purge handler: {missing_doc}"
    assert not missing_user, f"tables with user columns but no registered purge handler: {missing_user}"
    # every store can be verified, and names real tables
    names = {r["t"] for r in cols}
    for s in registry.load().values():
        for kind in ("document", "user"):
            if s.purge(kind) is not None and s.kind != "cache":
                assert s.verify(kind) is not None, f"{s.name} has no {kind} verify"
        for t in (*s.doc_tables, *s.user_tables):
            assert t in names, f"store {s.name} names unknown table {t}"


# ---------------------------------------------------------------- helpers


@pytest.fixture
def raw_copies_on(monkeypatch):
    """The legacy configuration (raw text blobs and kept staging batches): the gate must reach them too."""
    monkeypatch.setattr(settings(), "doc_text_blobs", True)
    monkeypatch.setattr(settings(), "keep_sync_batches", True)


@pytest.fixture(autouse=True)
def _clock():
    lifecycle.reset_clock()
    yield
    lifecycle.reset_clock()


async def files_connector(tid, root) -> str:
    cid = str(uuid.uuid4())
    await allow_file_roots(tid, root)
    async with db.tenant_conn(tid) as conn:
        await conn.execute("INSERT INTO connector (id, tenant_id, kind, name, config) VALUES (%s, %s, 'files', 'f', "
                           "%s::jsonb)", (cid, tid, json.dumps({"root": str(root)})))
    return cid


async def sync(tid, cid) -> dict:
    return (await queue.wait(await cs.start_sync(tid, cid), 120))["result"]


async def project(tid) -> None:
    from agentsearch import index
    await index.setup_all()
    while await run_once(tenant_id=tid) > 0:
        pass


async def wait_request(tid, rid, timeout_s: float = 90) -> dict:
    for _ in range(int(timeout_s / 0.2)):
        async with db.tenant_conn(tid) as conn:
            r = await (await conn.execute("SELECT * FROM erasure_request WHERE id = %s", (rid,))).fetchone()
        if r["state"] in ("completed", "failed", "cancelled"):
            return r
        await asyncio.sleep(0.2)
    raise AssertionError(f"erasure {rid} did not finish: {r['state']} {r['error']}")


async def q(tid, sql, *args):
    async with db.system_conn() as conn:
        return await (await conn.execute(sql, args)).fetchall()


def client(api, key):
    return httpx.AsyncClient(base_url=api, headers={"Authorization": f"Bearer {key}"}, timeout=60)


# ---------------------------------------------------------------- the gate: document erasure


async def test_document_erasure_gate(stack, tenant_factory, tmp_path, raw_copies_on):
    canary = f"zqcanary{uuid.uuid4().hex[:10]}"
    t = await tenant_factory("alice@acme.test")
    tid = t["tenant_id"]
    (tmp_path / f"{canary}-plan.md").write_text(
        f"# Falcon plan {canary}\n\nThe falcon budget for {canary} is seven million dollars, approved in March.")
    (tmp_path / "other.md").write_text("# Other\n\nThe heron budget is two million dollars.")
    cid = await files_connector(tid, tmp_path)
    async with client(stack["api"], t["api_key"]) as http:
        r = await http.post("/v1/monitors", json={"query": "falcon budget"})
        assert r.status_code == 201, r.text
        res = await sync(tid, cid)
        assert res["upserted"] == 2, res
        await project(tid)
        did = f"{cid}:{canary}-plan.md"
        other = f"{cid}:other.md"
        assert (await http.get(f"/v1/documents/{did}")).status_code == 200  # document_read audit row
        r = await http.post("/v1/search", json={"objective": "falcon budget", "queries": ["falcon budget"],
                                                "mode": "fast"})
        assert did in [x["doc_id"] for x in r.json()["results"]]
        r = await http.post("/v1/chat/sessions", json={"title": "t"})
        sid = r.json()["id"]
        r = await http.post(f"/v1/chat/sessions/{sid}/messages", json={"message": "What is the falcon budget?",
                                                                         "tier": "lite"})
        run_id = r.json()["run_id"]
        run = await wait_run(http, run_id)
        assert run["status"] == "completed"
        await audit.drain()

        # the canary is everywhere before the erasure (proves the scan sees each kind of store)
        before = await scan.scan(canary)
        kinds = {k.split(":")[0] for k in before}
        for loc in ("postgres:document", "postgres:document_version", "postgres:chunk", "postgres:chunk_index",
                    "postgres:run_event", "postgres:run_retrieval", "postgres:monitor_event", "postgres:access_log"):
            assert loc in before, (loc, before)
        assert {"objects", "valkey"} <= kinds, before
        if "opensearch" in settings().index_backends:
            assert "opensearch" in kinds, before

        # phase 1: invisible at once
        r = await http.post("/v1/tenant/erasure-requests/documents", json={"doc_id": did})
        assert r.status_code == 202, r.text
        req = r.json()
        assert req["state"] in ("scheduled", "running", "completed") and req["reason"] == "admin_request"
        assert (await http.get(f"/v1/documents/{did}")).status_code == 404

        # phase 2 within the SLA, then nothing anywhere
        done = await wait_request(tid, req["id"])
        assert done["state"] == "completed", done["error"]
        lifecycle.advance(hours=settings().erasure_sla_hours + 0.01)
        assert lifecycle.now() > done["due_at"] >= done["completed_at"]
        assert await scan.scan(canary) == {}
        s = registry.Subject("document", tid, req["id"], lifecycle.erased_ref(tid, did), doc_id=did,
                             connector_id=cid, source_id=f"{canary}-plan.md")
        for st in registry.ordered("document"):
            assert await st.verify("document")(s) == 0, st.name

        # the other document and the run survive; the run's answer is withdrawn, its citation is a tombstone
        assert (await http.get(f"/v1/documents/{other}")).status_code == 200
        run = (await http.get(f"/v1/runs/{run_id}")).json()
        assert run["status"] == "completed"
        cits = [c for fb in (run["basis"] or {}).values() for c in fb["citations"]]
        assert any(c.get("erased") and c["doc_id"].startswith("erased:") for c in cits), cits

        # receipt: subject cleared, digest verifies, per-store counts
        r = (await http.get(f"/v1/tenant/erasure-requests/{req['id']}")).json()
        assert r["subject"] is None and r["receipt_digest"] == pipeline.digest(r["receipt"])
        rc = r["receipt"]
        assert rc["within_sla"] and rc["subject_key"] == pipeline.subject_key(tid, "document", did)
        by = {x["store"]: x for x in rc["stores"]}
        assert by["document"]["purged"] > 0 and by["object_store"]["purged"] > 0 and by["runs"]["purged"] > 0
        assert all(x["remaining"] in (0, None) for x in rc["stores"])
        v = (await http.post(f"/v1/tenant/erasure-requests/{req['id']}/verify", json={"subject_id": did})).json()
        assert v["digest_ok"] and v["subject_matches"] and v["verified"], v
        v = (await http.post(f"/v1/tenant/erasure-requests/{req['id']}/verify", json={"subject_id": other})).json()
        assert v["subject_matches"] is False
        await audit_after_erasure(tid, req["id"], "erasure", admin_user=t["user_id"])

        # re-sync: the source still has the same file -> the tombstone drops it
        res = await sync(tid, cid)
        assert res["upserted"] == 0, res
        assert await q(tid, "SELECT 1 FROM document WHERE tenant_id = %s AND id = %s", tid, did) == []
        found = await scan.scan(canary)
        # only the connector's listing of the source (the path of an item the source still has), in the connector
        # checkpoint and the sync task's copy of it; no content
        assert set(found) <= {"postgres:connector", "postgres:task"}, found

        # the source changes the item -> ingested again, tombstone lifted
        (tmp_path / f"{canary}-plan.md").write_text(f"# Falcon plan {canary}\n\nRevised: nine million dollars.")
        res = await sync(tid, cid)
        assert res["upserted"] == 1, res
        assert await q(tid, "SELECT 1 FROM erasure_tombstone WHERE tenant_id = %s", tid) == []
    from ._retrieval_seed import purge_tenant_index
    await purge_tenant_index(tid)


async def audit_after_erasure(tid, request_id, reason_prefix: str, admin_user: str) -> None:
    """Hash chain contract: redaction only rewrote payload columns, marked the rows, and the hash chain still verifies;
    the request and its completion are audit events (admin, then system)."""
    from agentsearch import audit_chain
    red = await q(tid, "SELECT redaction_reason, redacted_at FROM access_log WHERE tenant_id = %s "
                  "AND redacted_at IS NOT NULL", tid)
    assert red and {r["redaction_reason"] for r in red} == {f"{reason_prefix}:{request_id}"}
    rep = await audit_chain.verify(tid)
    assert rep.ok and rep.redacted == len(red), rep.problems
    ev = {r["action"]: r for r in await q(
        tid, "SELECT action, actor_kind, actor_user_id FROM access_log WHERE tenant_id = %s AND target_id = %s",
        tid, str(request_id))}
    assert ev["erasure_requested"]["actor_kind"] == "human" and str(ev["erasure_requested"]["actor_user_id"]) == \
        str(admin_user)
    assert ev["erasure_completed"]["actor_kind"] == "system"


# ---------------------------------------------------------------- the gate: user erasure


async def test_user_erasure_gate(stack, tenant_factory, tmp_path):
    canary = f"zqcanary{uuid.uuid4().hex[:10]}"
    admin = await tenant_factory("admin@acme.test")
    tid = admin["tenant_id"]
    bob = await tenant_factory("bob@acme.test", tenant=admin["tenant"])
    (tmp_path / "plan.md").write_text("# Plan\n\nThe osprey budget is three million dollars.")
    cid = await files_connector(tid, tmp_path)
    await sync(tid, cid)
    await project(tid)
    async with db.system_conn() as conn:
        await conn.execute("UPDATE app_user SET display_name = %s WHERE id = %s", (f"Bob {canary}", bob["user_id"]))
        await conn.execute("INSERT INTO document_acl (tenant_id, doc_id, principal) VALUES (%s, %s, 'public') "
                           "ON CONFLICT DO NOTHING", (tid, f"{cid}:plan.md"))
    await project(tid)
    async with client(stack["api"], bob["api_key"]) as http:
        assert (await http.post("/v1/monitors", json={"query": f"osprey {canary}"})).status_code == 201
        await http.post("/v1/search", json={"objective": f"osprey budget {canary}", "queries": [f"osprey {canary}"],
                                            "mode": "fast"})
        r = await http.post("/v1/chat/sessions", json={"title": f"session {canary}"})
        sid = r.json()["id"]
        r = await http.post(f"/v1/chat/sessions/{sid}/messages",
                            json={"message": f"What is the osprey budget {canary}?", "tier": "lite"})
        run = await wait_run(http, r.json()["run_id"])
        assert run["status"] == "completed"
        await audit.drain()
        before = await scan.scan(canary)
        for loc in ("postgres:run", "postgres:chat_session", "postgres:monitor", "postgres:access_log",
                    "postgres:app_user"):
            assert loc in before, (loc, before)
        assert any(k.startswith("valkey:") for k in before), before

    async with db.tenant_conn(tid) as conn:  # an admin event about bob names him in details (role_changed etc.)
        await audit.record(conn, tid, "role_changed", actor_kind="operator", target_type="user",
                           target_id=bob["user_id"], details={"email": "Bob@acme.test", "from": "member", "to": "member"})
    async with client(stack["api"], admin["api_key"]) as http:
        assert (await http.post("/v1/tenant/erasure-requests/users",
                                json={"user_id": admin["user_id"]})).status_code == 409  # not yourself
        r = await http.post("/v1/tenant/erasure-requests/users", json={"user_id": bob["user_id"]})
        assert r.status_code == 202, r.text
        req = r.json()
    async with client(stack["api"], bob["api_key"]) as http:  # keys revoked in phase 1
        assert (await http.get("/v1/me")).status_code == 401
    done = await wait_request(tid, req["id"])
    assert done["state"] == "completed", done["error"]
    lifecycle.advance(hours=settings().erasure_sla_hours + 0.01)
    assert lifecycle.now() > done["due_at"] >= done["completed_at"]
    assert await scan.scan(canary) == {}
    s = registry.Subject("user", tid, req["id"], "x", user_id=bob["user_id"], email="bob@acme.test")
    for st in registry.ordered("user"):
        v = st.verify("user")
        if v is not None:
            assert await v(s) == 0, st.name
    # the audit trail of bob's accesses stays, pseudonymised
    rows = await q(tid, "SELECT query, actor_email FROM access_log WHERE tenant_id = %s AND actor_user_id = %s",
                   tid, bob["user_id"])
    assert rows and all(r["query"] is None and r["actor_email"].startswith("erased:") for r in rows)
    [ev] = await q(tid, "SELECT details FROM access_log WHERE tenant_id = %s AND action = 'role_changed' "
                   "AND target_id = %s", tid, bob["user_id"])
    assert ev["details"]["email"].startswith("erased:") and ev["details"]["to"] == "member"
    await audit_after_erasure(tid, req["id"], "dsar", admin_user=admin["user_id"])
    # the document bob read is untouched
    assert await q(tid, "SELECT 1 FROM document WHERE tenant_id = %s AND id = %s", tid, f"{cid}:plan.md")
    from ._retrieval_seed import purge_tenant_index
    await purge_tenant_index(tid)


# ---------------------------------------------------------------- source deletion, grace, re-creation


async def test_source_deletion_is_purged_after_grace_and_recreation_cancels(stack, tenant_factory,
                                                                             tmp_path):
    t = await tenant_factory()
    tid = t["tenant_id"]
    (tmp_path / "a.md").write_text("# A\n\nalpha text")
    (tmp_path / "b.md").write_text("# B\n\nbeta text")
    cid = await files_connector(tid, tmp_path)
    await sync(tid, cid)
    a, b = f"{cid}:a.md", f"{cid}:b.md"
    (tmp_path / "a.md").unlink()
    moved = (tmp_path / "b.md").read_text()
    (tmp_path / "b.md").unlink()
    res = await sync(tid, cid)
    assert res["deleted"] == 2
    reqs = {r["subject"]["doc_id"]: r for r in await q(
        tid, "SELECT * FROM erasure_request WHERE tenant_id = %s", tid)}
    assert set(reqs) == {a, b} and all(r["reason"] == "source_deleted" and r["state"] == "scheduled"
                                       for r in reqs.values())
    # b comes back during the grace period: its erasure is cancelled, the document lives again
    (tmp_path / "b.md").write_text(moved)
    res = await sync(tid, cid)
    assert res["upserted"] == 1
    states = {r["id"]: r["state"] for r in await q(tid, "SELECT id, state FROM erasure_request WHERE tenant_id = %s",
                                                    tid)}
    assert states[reqs[b]["id"]] == "cancelled" and states[reqs[a]["id"]] == "scheduled"
    # the grace ends (lifecycle clock): the sweep releases a's erasure, which completes; b is untouched
    assert (await retention.release_due(tenant_id=tid))["released"] == 0
    lifecycle.advance(hours=settings().erasure_source_delete_grace_hours + 0.1)
    assert (await retention.release_due(tenant_id=tid))["released"] == 1
    done = await wait_request(tid, reqs[a]["id"])
    assert done["state"] == "completed"
    assert await q(tid, "SELECT 1 FROM document WHERE id = %s", a) == []
    assert (await q(tid, "SELECT deleted FROM document WHERE id = %s", b))[0]["deleted"] is False
    # source_deleted leaves no tombstone: the source may re-create the item
    assert await q(tid, "SELECT 1 FROM erasure_tombstone WHERE tenant_id = %s", tid) == []
    (tmp_path / "a.md").write_text("# A\n\nalpha text")
    res = await sync(tid, cid)
    assert res["upserted"] == 1


async def test_legal_hold_blocks_automatic_purge(stack, tenant_factory, tmp_path):
    t = await tenant_factory()
    tid = t["tenant_id"]
    (tmp_path / "a.md").write_text("# A\n\nalpha text")
    cid = await files_connector(tid, tmp_path)
    await sync(tid, cid)
    async with client(stack["api"], t["api_key"]) as http:
        r = await http.put("/v1/tenant/retention", json={"kind": "legal_hold", "connector_id": cid})
        assert r.status_code == 200, r.text
        (tmp_path / "a.md").unlink()
        assert (await sync(tid, cid))["deleted"] == 1
        assert await q(tid, "SELECT 1 FROM erasure_request WHERE tenant_id = %s", tid) == []
        await retention.retention_pass(tenant_id=tid)
        assert await q(tid, "SELECT 1 FROM erasure_request WHERE tenant_id = %s", tid) == []
        assert (await http.delete("/v1/tenant/retention", params={"kind": "legal_hold",
                                                                   "connector_id": cid})).status_code == 204
    out = await retention.retention_pass(tenant_id=tid)
    assert out["deleted_documents"] == 1
    r = (await q(tid, "SELECT id, reason, state FROM erasure_request WHERE tenant_id = %s", tid))[0]
    assert r["reason"] == "source_deleted"
    # past its SLA and not done: the erasure_overdue alert fires (counts only, no subject)
    from agentsearch import alerts
    async with db.system_conn() as conn:
        await conn.execute("UPDATE erasure_request SET due_at = now() - interval '1 minute' WHERE id = %s", (r["id"],))
    found = [f for f in await alerts.rule_erasure_overdue() if f["key"] == f"erasure_overdue:{tid}"]
    assert found and found[0]["severity"] == "critical" and "a.md" not in json.dumps(found, default=str)


# ---------------------------------------------------------------- resumable, idempotent


class _Task:
    """The parts of TaskContext run_erasure uses, with checkpoints kept in memory."""

    def __init__(self, rid, checkpoint=None):
        self.payload = {"request_id": str(rid)}
        self.checkpoint = checkpoint
        self.attempt, self.max_attempts = 1, 3

    async def save(self, cp):
        self.checkpoint = json.loads(json.dumps(cp))


async def test_erasure_resumes_after_a_crash_and_handlers_are_idempotent(tenant_factory, tmp_path, monkeypatch):
    from agentsearch.lifecycle import stores

    t = await tenant_factory()
    tid = t["tenant_id"]
    (tmp_path / "a.md").write_text("# A\n\nalpha text " * 50)
    cid = await files_connector(tid, tmp_path)
    async with workers():
        await sync(tid, cid)
    did = f"{cid}:a.md"
    async with db.tenant_conn(tid) as conn:
        req = await pipeline.file_document(conn, tid, did, "admin_request", delay_h=10)
    # drive the task by hand (run_after is 10 h away, so no worker claims it). The object store handler "crashes" the first time.
    calls = {"n": 0}
    real = registry.STORES["object_store"].purge_document

    async def crashing(s):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("worker killed")
        return await real(s)

    monkeypatch.setattr(registry.STORES["object_store"], "purge_document", crashing)
    task = _Task(req["id"])
    with pytest.raises(RuntimeError):
        await pipeline.run_erasure(task)
    done_before = set(task.checkpoint["stores"])
    assert "runs" in done_before and "object_store" not in done_before and "document" not in done_before
    # the resumed attempt skips what is done (their handlers are not called again) and finishes
    seen = []
    for name in done_before:
        st = registry.STORES[name]
        orig = st.purge_document

        async def spy(s, _o=orig, _n=name):
            seen.append(_n)
            return await _o(s)
        monkeypatch.setattr(st, "purge_document", spy)
    out = await pipeline.run_erasure(_Task(req["id"], task.checkpoint))
    assert out["state"] == "completed" and seen == []
    # every handler again: idempotent, nothing left
    s = registry.Subject("document", tid, str(req["id"]), lifecycle.erased_ref(tid, did), doc_id=did,
                         connector_id=cid, source_id="a.md")
    for st in registry.ordered("document"):
        await st.purge_document(s)
        assert await st.verify_document(s) == 0, st.name
    async with db.system_conn() as conn:
        await queue.request_cancel(conn, task_id=req["task_id"])
        await conn.execute("UPDATE task SET state = 'cancelled' WHERE id = %s", (req["task_id"],))
    assert stores.NotYet  # exported for handlers that must wait for live runs


# ---------------------------------------------------------------- retention and raw copies


async def test_raw_copies_off_by_default(tenant_factory, tmp_path):
    assert settings().doc_text_blobs is False and settings().keep_sync_batches is False
    t = await tenant_factory()
    tid = t["tenant_id"]
    (tmp_path / "a.md").write_text("# A\n\nalpha text")
    cid = await files_connector(tid, tmp_path)
    async with workers():
        assert (await sync(tid, cid))["upserted"] == 1
    assert objstore.list_keys(f"docs/{tid}") == [] and objstore.list_keys(f"batches/{tid}") == []
    v = (await q(tid, "SELECT raw_ref, text FROM document_version WHERE tenant_id = %s", tid))[0]
    assert v["raw_ref"] is None and "alpha text" in v["text"]


async def test_retention_runs_versions_and_staging(stack, tenant_factory, tmp_path, monkeypatch):
    t = await tenant_factory()
    tid = t["tenant_id"]
    (tmp_path / "a.md").write_text("# A\n\nalpha text")
    cid = await files_connector(tid, tmp_path)
    await sync(tid, cid)
    (tmp_path / "a.md").write_text("# A\n\nalpha text, revised")
    await sync(tid, cid)
    async with client(stack["api"], t["api_key"]) as http:
        r = await http.post("/v1/chat/sessions", json={"title": "t"})
        r = await http.post(f"/v1/chat/sessions/{r.json()['id']}/messages", json={"message": "alpha?", "tier": "lite"})
        await wait_run(http, r.json()["run_id"])
        # per-tenant policy overrides the default; per-connector for versions
        assert (await http.put("/v1/tenant/retention", json={"kind": "runs", "days": 10})).status_code == 200
        assert (await http.put("/v1/tenant/retention", json={"kind": "runs", "connector_id": cid,
                                                             "days": 1})).status_code == 422
        assert (await http.put("/v1/tenant/retention", json={"kind": "superseded_versions", "connector_id": cid,
                                                             "days": 5})).status_code == 200
        pol = (await http.get("/v1/tenant/retention")).json()
        assert {(p["kind"], p["days"]) for p in pol["policies"]} == {("runs", 10), ("superseded_versions", 5)}
    objstore.put_text(f"batches/{tid}/{cid}/orphan.ndjson", "{}")
    out = await retention.retention_pass(tenant_id=tid)
    assert out["runs"] == 0 and out["superseded_versions"] == 0
    lifecycle.advance(days=6)
    out = await retention.retention_pass(tenant_id=tid)
    assert out["superseded_versions"] == 1 and out["runs"] == 0
    assert [r["version"] for r in await q(tid, "SELECT version FROM document_version WHERE tenant_id = %s",
                                         tid)] == [2]
    lifecycle.advance(days=5)
    out = await retention.retention_pass(tenant_id=tid)
    assert out["runs"] == 1
    assert await q(tid, "SELECT 1 FROM run WHERE tenant_id = %s", tid) == []
    assert await q(tid, "SELECT 1 FROM chat_session WHERE tenant_id = %s", tid) == []
    await retention.retention_pass()  # all tenants: staging cleanup included
    assert objstore.list_keys(f"batches/{tid}") == []


async def test_unseen_documents_are_erased(stack, tenant_factory, tmp_path):
    t = await tenant_factory()
    tid = t["tenant_id"]
    (tmp_path / "a.md").write_text("# A\n\nalpha text")
    cid = await files_connector(tid, tmp_path)
    await sync(tid, cid)
    async with db.tenant_conn(tid) as conn:
        await conn.execute("INSERT INTO retention_policy (tenant_id, kind, connector_id, days) "
                           "VALUES (%s, 'unseen_documents', %s, 7)", (tid, cid))
    assert (await retention.retention_pass(tenant_id=tid))["unseen_documents"] == 0
    async with db.system_conn() as conn:  # the connector was created 8 days ago (simulated) and last synced then
        await conn.execute("UPDATE connector SET created_at = now() - interval '8 days' WHERE id = %s", (cid,))
        await conn.execute("UPDATE sync_run SET finished_at = now() - interval '8 days' WHERE connector_id = %s",
                           (cid,))
    assert (await retention.retention_pass(tenant_id=tid))["unseen_documents"] == 1
    r = (await q(tid, "SELECT id, reason FROM erasure_request WHERE tenant_id = %s", tid))[0]
    assert r["reason"] == "retention"
    assert (await wait_request(tid, r["id"]))["state"] == "completed"
    assert await q(tid, "SELECT 1 FROM document WHERE tenant_id = %s", tid) == []


async def test_clean_raw_copies_of_an_existing_install(tenant_factory, tmp_path, raw_copies_on):
    from agentsearch.lifecycle import ops
    t = await tenant_factory()
    tid = t["tenant_id"]
    (tmp_path / "a.md").write_text("# A\n\nalpha text")
    cid = await files_connector(tid, tmp_path)
    async with workers():
        await sync(tid, cid)
    v = (await q(tid, "SELECT doc_id, raw_ref FROM document_version WHERE tenant_id = %s", tid))[0]
    assert v["raw_ref"] and objstore.exists(v["raw_ref"]) and objstore.list_keys(f"batches/{tid}")
    # a pre-0038 version whose text is only in the blob is kept
    legacy = f"docs/{tid}/{cid}:legacy.md/1.txt"
    objstore.put_text(legacy, "legacy text")
    async with db.system_conn() as conn:
        await conn.execute("INSERT INTO document (tenant_id, id, connector_id, source_id, content_hash, raw_ref) "
                           "VALUES (%s, %s, %s, 'legacy.md', 'h', %s)", (tid, f"{cid}:legacy.md", cid, legacy))
        await conn.execute("INSERT INTO document_version (tenant_id, doc_id, version, content_hash, raw_ref) "
                           "VALUES (%s, %s, 1, 'h', %s)", (tid, f"{cid}:legacy.md", legacy))
    preview = await ops.clean_raw()
    assert preview["applied"] is False and preview["text_blobs_deletable"] >= 1 and objstore.exists(v["raw_ref"])
    assert preview["text_blobs_kept_no_pg_text"] >= 1
    out = await ops.clean_raw(apply=True)
    assert out["objects_deleted"] >= 2
    assert not objstore.exists(v["raw_ref"]) and objstore.exists(legacy)
    assert objstore.list_keys(f"batches/{tid}") == []
    assert (await q(tid, "SELECT raw_ref FROM document_version WHERE doc_id = %s", v["doc_id"]))[0]["raw_ref"] is None
    st = await ops.status()
    assert st["raw_text_blobs"]["keep"] >= 1 and "erasure_overdue" in st
