"""Seed helper for retrieval integration tests: PG rows + object store + direct writes into every configured
chunk index (Postgres chunk_index and/or OpenSearch), bypassing the projector so tests can seed a lagging index."""
import uuid

from agentsearch import db, index, objstore, tei
from agentsearch.config import settings
from agentsearch.index.mappings import ensure_indices, os_client


async def seed_connector(tenant_id: str) -> str:
    cid = str(uuid.uuid4())
    async with db.tenant_conn(tenant_id) as conn:
        await conn.execute("INSERT INTO connector (id, tenant_id, kind, name) VALUES (%s, %s, 'files', 'seed')",
                           (cid, tenant_id))
    return cid


async def seed_doc(tenant_id: str, connector_id: str, key: str, title: str, text: str, acl: list[str],
                   version: int = 1, chunks: list[str] | None = None, index_acl: list[str] | None = None) -> str:
    """Insert document/acl/chunk rows, store raw text, and index chunks into every configured backend."""
    if "opensearch" in index.configured():
        await ensure_indices()
    doc_id = f"{connector_id}:{key}"
    chunks = chunks or [text]
    embs = await tei.embed(chunks)
    ref = f"docs/{tenant_id}/{doc_id}/{version}.txt"
    objstore.put_text(ref, text)
    async with db.tenant_conn(tenant_id) as conn:
        await conn.execute(
            """INSERT INTO document (tenant_id, id, connector_id, source_id, title, uri, version, content_hash,
                                     raw_ref, source_updated_at)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s, now())""",
            (tenant_id, doc_id, connector_id, key, title, f"file:///{key}", version, uuid.uuid4().hex, ref))
        for pr in acl:
            await conn.execute("INSERT INTO document_acl (tenant_id, doc_id, principal) VALUES (%s,%s,%s)",
                               (tenant_id, doc_id, pr))
        for i, (c, e) in enumerate(zip(chunks, embs)):
            await conn.execute(
                "INSERT INTO chunk (tenant_id, doc_id, doc_version, ordinal, chunk_id, text, embedding) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s)", (tenant_id, doc_id, version, i, f"{doc_id}#{version}#{i}", c, e))
        # Mark the trigger-written outbox rows processed in the SAME transaction: a running projector (dev
        # stack, another test run) must never see them, or it re-projects Postgres state over the hand-seeded
        # index (e.g. a deliberately lagging ACL) between this commit and the drain below. The acl_set trigger is
        # deferred to commit: fire it first so its document update's outbox rows are marked too.
        await conn.execute("SET CONSTRAINTS ALL IMMEDIATE")
        await conn.execute("UPDATE outbox SET processed_at = now() WHERE tenant_id = %s AND processed_at IS NULL",
                           (tenant_id,))
    await index_chunks(tenant_id, connector_id, doc_id, title, version, chunks, embs, index_acl or acl)
    await drain_outbox(tenant_id)
    return doc_id


async def index_chunks(tenant_id, connector_id, doc_id, title, version, chunks, embs, acl):
    if "postgres" in index.configured():
        await _pg_index_chunks(tenant_id, connector_id, doc_id, title, version, chunks, embs, acl)
    if "opensearch" in index.configured():
        await _os_index_chunks(tenant_id, connector_id, doc_id, title, version, chunks, embs, acl)


async def _pg_index_chunks(tenant_id, connector_id, doc_id, title, version, chunks, embs, acl):
    """chunk_index rows carrying the acl_set of `acl` (which may differ from document_acl: a lagging index)."""
    async with db.system_conn() as conn:
        for i, (c, e) in enumerate(zip(chunks, embs)):
            await conn.execute(
                """INSERT INTO chunk_index (tenant_id, chunk_id, doc_id, doc_version, ordinal, connector_id,
                                            acl_set_id, title, text, uri, source_updated_at, embedding)
                   VALUES (%s, %s, %s, %s, %s, %s, acl_set_for(%s, %s::text[], '{}'), %s, %s, %s,
                           '2026-01-01T00:00:00Z', %s::real[]::halfvec)
                   ON CONFLICT (tenant_id, chunk_id) DO UPDATE SET acl_set_id = EXCLUDED.acl_set_id""",
                (tenant_id, f"{doc_id}#{version}#{i}", doc_id, version, i, connector_id, tenant_id, list(acl),
                 title, c, f"file:///{doc_id}", e))


async def _os_index_chunks(tenant_id, connector_id, doc_id, title, version, chunks, embs, acl):
    body = []
    for i, (c, e) in enumerate(zip(chunks, embs)):
        cid = f"{doc_id}#{version}#{i}"
        body.append({"index": {"_index": settings().chunks_index, "_id": cid}})
        body.append({"tenant_id": tenant_id, "doc_id": doc_id, "chunk_id": cid, "connector_id": connector_id,
                     "doc_version": version, "ordinal": i, "title": title, "text": c, "uri": f"file:///{doc_id}",
                     "acl": acl, "source_updated_at": "2026-01-01T00:00:00Z", "embedding": e})
    r = await os_client().bulk(body=body, refresh=True)
    assert not r["errors"], r


async def drain_outbox(tenant_id: str) -> None:
    """Mark this tenant's outbox rows processed so a running projector does not overwrite the seeded index."""
    async with db.system_conn() as conn:
        await conn.execute("UPDATE outbox SET processed_at = now() WHERE tenant_id = %s AND processed_at IS NULL",
                           (tenant_id,))


async def purge_tenant_index(tenant_id: str) -> None:
    for ix in index.writers():
        await ix.drop_tenant(tenant_id)


async def pg_mutate_silently(tenant_id: str, statements: list[tuple[str, tuple]]) -> None:
    """Run PG changes and mark their trigger-written outbox rows processed in the SAME transaction, so a live
    projector never sees them (simulates index lag deterministically)."""
    async with db.system_conn() as conn:
        for sql, params in statements:
            await conn.execute(sql, params)
        await conn.execute("SET CONSTRAINTS ALL IMMEDIATE")  # fire the deferred acl_set trigger now
        await conn.execute("UPDATE outbox SET processed_at = now() WHERE tenant_id = %s AND processed_at IS NULL",
                           (tenant_id,))
