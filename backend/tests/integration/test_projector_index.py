import pytest
from projector_support import drain, indexed_chunks, new_connector, put_doc, set_acl

from agentsearch import db
from agentsearch.projector import lag_seconds, run_once

pytestmark = pytest.mark.integration


async def test_new_doc_indexed_with_acl(tenant_factory):
    t = await tenant_factory()
    tid = t["tenant_id"]
    cid = await new_connector(tid)
    doc = await put_doc(tid, cid, "a.md", "Alpha", ["first chunk", "second chunk"], ["group:eng", "user:x@y"],
                        first=True)
    assert await drain(tid) > 0
    got = await indexed_chunks(tid, doc)
    assert set(got) == {f"{doc}#1#0", f"{doc}#1#1"}
    s = got[f"{doc}#1#0"]
    assert sorted(s["acl"]) == ["group:eng", "user:x@y"]
    assert s["tenant_id"] == tid and s["title"] == "Alpha" and s["doc_version"] == 1
    async with db.tenant_conn(tid) as conn:
        st = await (await conn.execute("SELECT indexed_version FROM index_state WHERE doc_id = %s",
                                       (doc,))).fetchone()
        pend = await (await conn.execute("SELECT count(*) n FROM outbox WHERE processed_at IS NULL")).fetchone()
    assert st["indexed_version"] == 1 and pend["n"] == 0
    assert await lag_seconds() >= 0


async def test_acl_change_reindexes_without_new_version(tenant_factory):
    t = await tenant_factory()
    tid = t["tenant_id"]
    cid = await new_connector(tid)
    doc = await put_doc(tid, cid, "a.md", "Alpha", ["c0"], ["group:eng"], first=True)
    await drain(tid)
    await set_acl(tid, doc, ["public"])
    assert await drain(tid) > 0
    got = await indexed_chunks(tid, doc)
    assert [s["acl"] for s in got.values()] == [["public"]]
    assert list(got) == [f"{doc}#1#0"]


async def test_new_version_replaces_old_chunks(tenant_factory):
    t = await tenant_factory()
    tid = t["tenant_id"]
    cid = await new_connector(tid)
    doc = await put_doc(tid, cid, "a.md", "Alpha", ["old0", "old1", "old2"], ["public"], first=True)
    await drain(tid)
    assert len(await indexed_chunks(tid, doc)) == 3
    await put_doc(tid, cid, "a.md", "Alpha v2", ["new0"], ["public"], version=2)
    await drain(tid)
    got = await indexed_chunks(tid, doc)
    assert set(got) == {f"{doc}#2#0"} and got[f"{doc}#2#0"]["title"] == "Alpha v2"


async def test_delete_removes_chunks(tenant_factory):
    t = await tenant_factory()
    tid = t["tenant_id"]
    cid = await new_connector(tid)
    doc = await put_doc(tid, cid, "a.md", "Alpha", ["c0"], ["public"], first=True)
    other = await put_doc(tid, cid, "b.md", "Beta", ["c0"], ["public"], first=True)
    await drain(tid)
    async with db.tenant_conn(tid) as conn:
        await conn.execute("UPDATE document SET deleted = true WHERE id = %s", (doc,))
        await conn.execute("DELETE FROM document_acl WHERE doc_id = %s", (doc,))
    await drain(tid)
    assert await indexed_chunks(tid, doc) == {}
    assert len(await indexed_chunks(tid, other)) == 1


async def test_replay_is_idempotent(tenant_factory):
    t = await tenant_factory()
    tid = t["tenant_id"]
    cid = await new_connector(tid)
    doc = await put_doc(tid, cid, "a.md", "Alpha", ["c0", "c1"], ["public"], first=True)
    await drain(tid)
    before = await indexed_chunks(tid, doc)
    async with db.system_conn() as conn:  # simulate replay: mark rows unprocessed again
        await conn.execute("UPDATE outbox SET processed_at = NULL WHERE tenant_id = %s", (tid,))
    assert await drain(tid) > 0
    assert await indexed_chunks(tid, doc) == before


async def test_tenant_filter(tenant_factory, exclusive_infra):
    a = await tenant_factory()
    b = await tenant_factory()
    ca, cb = await new_connector(a["tenant_id"]), await new_connector(b["tenant_id"])
    da = await put_doc(a["tenant_id"], ca, "x.md", "A doc", ["a"], ["public"], first=True)
    db_ = await put_doc(b["tenant_id"], cb, "x.md", "B doc", ["b"], ["public"], first=True)
    await drain(a["tenant_id"])
    assert len(await indexed_chunks(a["tenant_id"])) == 1
    assert await indexed_chunks(b["tenant_id"]) == {}  # B not projected yet (claim restricted to A)
    await drain(b["tenant_id"])
    assert set(await indexed_chunks(a["tenant_id"])) == {f"{da}#1#0"}
    assert set(await indexed_chunks(b["tenant_id"])) == {f"{db_}#1#0"}
    assert (await run_once(limit=1, tenant_id=a["tenant_id"])) == 0
