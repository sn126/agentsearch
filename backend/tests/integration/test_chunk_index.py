"""Postgres ChunkIndex: backfill without re-embedding, text in document_version, lexical-mode probe,
monitor matching in SQL, and that every backend's recall honours tenant + acl_set (deny wins)."""
import uuid

import pytest
from projector_support import drain, indexed_chunks, new_connector, put_doc, visible_in_index

from agentsearch import acl, db, doctext, index, objstore
from agentsearch.config import settings
from agentsearch.index import backfill, monitors, pg
from agentsearch.ingest import writer

pytestmark = pytest.mark.integration


async def _quiet(tid):
    """Mark the tenant's outbox processed without projecting (as if the index predates the documents)."""
    async with db.system_conn() as conn:
        await conn.execute("UPDATE outbox SET processed_at = now() WHERE tenant_id = %s AND processed_at IS NULL",
                           (tid,))


async def test_backfill_builds_index_from_stored_chunks(tenant_factory):
    t = await tenant_factory()
    tid = t["tenant_id"]
    cid = await new_connector(tid)
    a = await put_doc(tid, cid, "a.md", "Alpha", ["a0", "a1"], ["group:eng"], first=True)
    b = await put_doc(tid, cid, "b.md", "Beta", ["b0"], ["public"], first=True)
    gone = await put_doc(tid, cid, "c.md", "Gamma", ["c0"], ["public"], first=True)
    await _quiet(tid)
    async with db.system_conn() as conn:  # a stale row of a deleted document must be pruned
        await conn.execute("UPDATE document SET deleted = true WHERE id = %s", (gone,))
        await conn.execute(
            """INSERT INTO chunk_index (tenant_id, chunk_id, doc_id, doc_version, ordinal, connector_id, title, text,
                                        embedding) SELECT tenant_id, chunk_id, doc_id, doc_version, ordinal, %s, 'x',
                                        text, embedding::halfvec FROM chunk WHERE doc_id = %s""", (cid, gone))
    await _quiet(tid)
    rep = await backfill.backfill_index(tid)
    assert rep == {"documents": 2, "chunks": 3, "pruned": 1}
    async with db.system_conn() as conn:
        rows = await (await conn.execute(
            "SELECT c.chunk_id, c.embedding::real[] AS e, k.embedding AS want FROM chunk_index c "
            "JOIN chunk k USING (tenant_id, chunk_id) WHERE c.tenant_id = %s", (tid,))).fetchall()
    assert {r["chunk_id"] for r in rows} == {f"{a}#1#0", f"{a}#1#1", f"{b}#1#0"}
    assert all(r["e"] == r["want"] for r in rows)  # stored embedding reused (one-hot vectors are exact in fp16)
    got = await _pg_only(indexed_chunks, tid)
    assert got[f"{a}#1#0"]["acl"] == ["group:eng"] and got[f"{b}#1#0"]["acl"] == ["public"]
    assert await backfill.backfill_index(tid) == rep | {"pruned": 0}  # idempotent


async def _pg_only(fn, *args):
    s = settings()
    old = s.index_backends
    s.index_backends = "postgres"
    try:
        return await fn(*args)
    finally:
        s.index_backends = old


async def test_writer_stores_text_in_document_version_and_reads_use_it(tenant_factory, monkeypatch):
    t = await tenant_factory()
    tid = t["tenant_id"]
    cid = await new_connector(tid)
    monkeypatch.setattr(settings(), "doc_text_blobs", False)  # no object-store copy at all
    monkeypatch.setattr(writer.tei, "embed", _fake_embed)
    assert await writer.upsert_document(tid, cid, {"source_id": "n.md", "title": "Note", "text": "Body text v1.",
                                                   "acl": ["public"]}) == "new"
    did = writer.doc_id_for(cid, "n.md")
    async with db.tenant_conn(tid) as conn:
        row = await (await conn.execute("SELECT raw_ref FROM document WHERE id = %s", (did,))).fetchone()
        assert row["raw_ref"] is None
        assert (await doctext.texts(conn, [did]))[did]["text"] == "Body text v1."
    await writer.upsert_document(tid, cid, {"source_id": "n.md", "title": "Note", "text": "Body text v2.",
                                            "acl": ["public"]})
    async with db.tenant_conn(tid) as conn:
        got = await doctext.texts(conn, [did])
        versions = await (await conn.execute(
            "SELECT version, text FROM document_version WHERE doc_id = %s ORDER BY version", (did,))).fetchall()
    assert got[did]["text"] == "Body text v2." and got[did]["version"] == 2
    assert [(v["version"], v["text"]) for v in versions] == [(1, "Body text v1."), (2, "Body text v2.")]


async def _fake_embed(texts, batch=32):
    return [[0.0] * 383 + [1.0] for _ in texts]


async def test_text_backfill_copies_blobs_and_keeps_them(tenant_factory):
    t = await tenant_factory()
    tid = t["tenant_id"]
    cid = await new_connector(tid)
    did = await put_doc(tid, cid, "old.md", "Old", ["c0"], ["public"], first=True)
    ref = f"docs/{tid}/{did}/1.txt"
    objstore.put_text(ref, "legacy blob text")
    async with db.tenant_conn(tid) as conn:
        await conn.execute("UPDATE document SET raw_ref = %s WHERE id = %s", (ref, did))
        await conn.execute("INSERT INTO document_version (tenant_id, doc_id, version, content_hash, raw_ref) "
                           "VALUES (%s, %s, 1, 'h1', %s)", (tid, did, ref))
        assert (await doctext.texts(conn, [did]))[did]["text"] == "legacy blob text"  # fallback before backfill
    assert (await backfill.backfill_text(tid))["copied"] == 1
    async with db.tenant_conn(tid) as conn:
        v = await (await conn.execute("SELECT text FROM document_version WHERE doc_id = %s", (did,))).fetchone()
    assert v["text"] == "legacy blob text" and objstore.exists(ref)  # raw blob kept
    assert (await backfill.backfill_text(tid))["copied"] == 0


async def test_probe_reports_lexical_mode(monkeypatch):
    async with db.system_conn() as conn:
        auto = await pg.probe(conn)
        monkeypatch.setattr(settings(), "pg_lexical", "tsvector")
        forced = await pg.probe(conn)
    assert auto["vector"] and auto["lexical"] == ("bm25" if auto["pg_textsearch"] and auto["bm25_index"]
                                                  else "tsvector")
    assert forced["lexical"] == "tsvector"
    info = await index.describe()
    assert info["backend"] == settings().search_backend and "writers" in info


async def test_monitor_matching_needs_every_query_term():
    tid = uuid.uuid4()
    async with db.system_conn() as conn:
        await conn.execute("INSERT INTO tenant (id, name) VALUES (%s, %s)", (tid, f"t-mon-{tid.hex[:8]}"))
        uid = uuid.uuid4()
        ids = []
        for q in ("quarterly revenue", "revenue forecast", "the of and"):
            ids.append((await (await conn.execute(
                "INSERT INTO monitor (tenant_id, user_id, query) VALUES (%s, %s, %s) RETURNING id::text AS id",
                (tid, uid, q))).fetchone())["id"])
    try:
        got = await monitors.percolate(tid, "Quarterly report", "Revenues grew in the third quarter.")
        assert got == [ids[0]]  # stemmed (revenues ~ revenue), title and text together; stopword-only never matches
    finally:
        async with db.system_conn() as conn:
            await conn.execute("DELETE FROM tenant WHERE id = %s", (tid,))


async def test_recall_honours_deny_and_tenant_on_every_backend(tenant_factory):
    a = await tenant_factory("ann@acme.test", ["eng", "contractors"])
    b = await tenant_factory("bob@other.test", ["eng"])
    ca, cb = await new_connector(a["tenant_id"]), await new_connector(b["tenant_id"])
    allowed = await put_doc(a["tenant_id"], ca, "ok.md", "Ok", ["x"], ["group:eng"], first=True)
    denied = await put_doc(a["tenant_id"], ca, "no.md", "No", ["x"], ["group:eng"], first=True)
    async with db.tenant_conn(a["tenant_id"]) as conn:
        await conn.execute("INSERT INTO document_acl (tenant_id, doc_id, principal, effect) "
                           "VALUES (%s, %s, 'group:contractors', 'deny')", (a["tenant_id"], denied))
    other = await put_doc(b["tenant_id"], cb, "b.md", "B", ["x"], ["group:eng"], first=True)
    await drain(a["tenant_id"])
    await drain(b["tenant_id"])
    async with db.tenant_conn(a["tenant_id"]) as conn:
        pa = await acl.principals_for(conn, uuid.UUID(a["tenant_id"]), uuid.UUID(a["user_id"]))
    async with db.tenant_conn(b["tenant_id"]) as conn:
        pb = await acl.principals_for(conn, uuid.UUID(b["tenant_id"]), uuid.UUID(b["user_id"]))
    try:
        for backend in index.writer_names():
            assert await visible_in_index(pa, backend) == {allowed}, backend
            assert await visible_in_index(pb, backend) == {other}, backend
    finally:
        for ix in index.writers():
            await ix.drop_tenant(a["tenant_id"])
            await ix.drop_tenant(b["tenant_id"])
