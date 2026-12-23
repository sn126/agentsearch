"""`agentsearch index backfill`: build the Postgres chunk index from what is already stored, without re-embedding
(chunk.embedding real[] -> halfvec), and move document text into Postgres.

Idempotent and safe next to a running projector: each batch replaces the projection of its documents with their
current state (the same statement the projector runs), so whichever writes last writes the current state.
Steps:
  1. text:  document_version.text from the object-store blob (raw_ref) where it is still NULL; blobs are kept;
  2. index: chunk_index rows for every live document, in batches of documents, one transaction each;
  3. prune: chunk_index rows of documents that are deleted, gone or at another version;
  4. lexical: the BM25 index when pg_textsearch is installed (`agentsearch index lexical` does only this step).
"""
import asyncio
import time

from agentsearch import db, objstore
from agentsearch.index import pg


async def backfill_text(tenant_id: str | None = None, batch: int = 200) -> dict:
    copied = missing = 0
    last = ("00000000-0000-0000-0000-000000000000", "", 0)
    while True:
        async with db.system_conn() as conn:
            rows = await (await conn.execute(
                """SELECT tenant_id::text AS t, doc_id, version, raw_ref FROM document_version
                    WHERE text IS NULL AND raw_ref IS NOT NULL AND (%s::uuid IS NULL OR tenant_id = %s::uuid)
                      AND (tenant_id, doc_id, version) > (%s::uuid, %s, %s)
                    ORDER BY tenant_id, doc_id, version LIMIT %s""",
                (tenant_id, tenant_id, *last, batch))).fetchall()
            if not rows:
                break
            for r in rows:
                try:
                    text = await asyncio.to_thread(objstore.get_text, r["raw_ref"])
                except (FileNotFoundError, ValueError):
                    missing += 1
                    continue
                await conn.execute(
                    "UPDATE document_version SET text = %s WHERE tenant_id = %s AND doc_id = %s AND version = %s",
                    (text, r["t"], r["doc_id"], r["version"]))
                copied += 1
            last = (rows[-1]["t"], rows[-1]["doc_id"], rows[-1]["version"])
    return {"copied": copied, "missing_blobs": missing}


async def backfill_index(tenant_id: str | None = None, batch: int = 200) -> dict:
    ix = pg.PostgresChunkIndex()
    docs = 0
    last = ("00000000-0000-0000-0000-000000000000", "")
    while True:
        async with db.system_conn() as conn:
            rows = await (await conn.execute(
                """SELECT tenant_id, id FROM document
                    WHERE NOT deleted AND (%s::uuid IS NULL OR tenant_id = %s::uuid) AND (tenant_id, id) > (%s::uuid, %s)
                    ORDER BY tenant_id, id LIMIT %s""", (tenant_id, tenant_id, *last, batch))).fetchall()
            if not rows:
                break
            await ix.project(conn, [(r["tenant_id"], r["id"]) for r in rows])
            docs += len(rows)
            last = (str(rows[-1]["tenant_id"]), rows[-1]["id"])
    async with db.system_conn() as conn:
        pruned = (await conn.execute(
            """DELETE FROM chunk_index ci WHERE (%s::uuid IS NULL OR ci.tenant_id = %s::uuid) AND NOT EXISTS (
                 SELECT 1 FROM document d WHERE d.tenant_id = ci.tenant_id AND d.id = ci.doc_id AND NOT d.deleted
                    AND d.version = ci.doc_version)""", (tenant_id, tenant_id))).rowcount
        chunks = (await (await conn.execute(
            "SELECT count(*) AS n FROM chunk_index WHERE (%s::uuid IS NULL OR tenant_id = %s::uuid)",
            (tenant_id, tenant_id))).fetchone())["n"]
        await conn.execute("ANALYZE chunk_index")
    return {"documents": docs, "chunks": chunks, "pruned": pruned}


async def backfill(tenant_id: str | None = None, batch: int = 200, text: bool = True) -> dict:
    t0 = time.perf_counter()
    out: dict = {}
    if text:
        out["text"] = await backfill_text(tenant_id)
    out["index"] = await backfill_index(tenant_id, batch)
    out["lexical"] = await pg.create_bm25_index()
    out["seconds"] = round(time.perf_counter() - t0, 1)
    return out
