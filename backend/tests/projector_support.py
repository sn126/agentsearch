"""Seed helpers for projector tests (writes PG rows directly; no ingest pipeline)."""
import uuid

from agentsearch import db, index
from agentsearch.config import settings
from agentsearch.index.mappings import os_client
from agentsearch.projector import run_once


def vec(seed: int = 0) -> list[float]:
    v = [0.0] * 384
    v[seed % 384] = 1.0
    return v


async def new_connector(tenant_id) -> uuid.UUID:
    async with db.tenant_conn(tenant_id) as conn:
        r = await (await conn.execute(
            "INSERT INTO connector (tenant_id, name, kind, config) VALUES (%s, 'test', 'files', '{}') RETURNING id",
            (tenant_id,))).fetchone()
    return r["id"]


async def put_doc(tenant_id, connector_id, source_id, title, texts, acl, version=1, first=False):
    """Insert (first=True) or bump a document to `version` with the given chunk texts, one transaction."""
    doc_id = f"{connector_id}:{source_id}"
    async with db.tenant_conn(tenant_id) as conn:
        if first:
            await conn.execute(
                "INSERT INTO document (tenant_id, id, connector_id, source_id, title, version, content_hash) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (tenant_id, doc_id, connector_id, source_id, title, version, f"h{version}"))
        else:
            await conn.execute(
                "UPDATE document SET version = %s, title = %s, content_hash = %s WHERE tenant_id = %s AND id = %s",
                (version, title, f"h{version}", tenant_id, doc_id))
            await conn.execute("DELETE FROM document_acl WHERE tenant_id = %s AND doc_id = %s", (tenant_id, doc_id))
        for p in acl:
            await conn.execute("INSERT INTO document_acl (tenant_id, doc_id, principal) VALUES (%s, %s, %s)",
                               (tenant_id, doc_id, p))
        for i, t in enumerate(texts):
            await conn.execute(
                "INSERT INTO chunk (tenant_id, doc_id, doc_version, ordinal, chunk_id, text, embedding) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (tenant_id, doc_id, version, i, f"{doc_id}#{version}#{i}", t, vec(i)))
    return doc_id


async def set_acl(tenant_id, doc_id, acl):
    async with db.tenant_conn(tenant_id) as conn:
        await conn.execute("DELETE FROM document_acl WHERE tenant_id = %s AND doc_id = %s", (tenant_id, doc_id))
        for p in acl:
            await conn.execute("INSERT INTO document_acl (tenant_id, doc_id, principal) VALUES (%s, %s, %s)",
                               (tenant_id, doc_id, p))


async def drain(tenant_id) -> int:
    total = 0
    for _ in range(50):
        n = await run_once(tenant_id=tenant_id)
        total += n
        if n == 0:
            break
    return total


async def indexed_chunks(tenant_id, doc_id=None) -> dict[str, dict]:
    """chunk id -> projected fields (tenant_id, doc_id, doc_version, title, text, acl, acl_deny) as the projector
    wrote them. Every configured backend is read and they must agree (CI writes both Postgres and OpenSearch)."""
    views = []
    if "postgres" in index.configured():
        views.append(await _pg_chunks(tenant_id, doc_id))
    if "opensearch" in index.configured():
        views.append(await _os_chunks(tenant_id, doc_id))
    for v in views[1:]:
        assert v == views[0], f"chunk index backends disagree: {v} != {views[0]}"
    return views[0]


_FIELDS = ("tenant_id", "doc_id", "doc_version", "title", "text")


async def _pg_chunks(tenant_id, doc_id=None) -> dict[str, dict]:
    async with db.system_conn() as conn:
        rows = await (await conn.execute(
            """SELECT c.chunk_id, c.tenant_id::text, c.doc_id, c.doc_version, c.title, c.text,
                      coalesce(s.allow, '{}') AS acl, coalesce(s.deny, '{}') AS acl_deny
                 FROM chunk_index c LEFT JOIN acl_set s ON s.id = c.acl_set_id
                WHERE c.tenant_id = %s AND (%s::text IS NULL OR c.doc_id = %s)""",
            (str(tenant_id), doc_id, doc_id))).fetchall()
    return {r["chunk_id"]: {**{k: r[k] for k in _FIELDS}, "acl": sorted(r["acl"]), "acl_deny": sorted(r["acl_deny"])}
            for r in rows}


async def _os_chunks(tenant_id, doc_id=None) -> dict[str, dict]:
    filt = [{"term": {"tenant_id": str(tenant_id)}}]
    if doc_id:
        filt.append({"term": {"doc_id": doc_id}})
    r = await os_client().search(index=settings().chunks_index,
                                 body={"size": 1000, "query": {"bool": {"filter": filt}}})
    return {h["_id"]: {**{k: h["_source"][k] for k in _FIELDS}, "acl": sorted(h["_source"]["acl"]),
                       "acl_deny": sorted(h["_source"].get("acl_deny", []))} for h in r["hits"]["hits"]}


async def visible_in_index(p, backend: str, vec: list[float] | None = None) -> set[str]:
    """doc ids that p's recall can return from one chunk index backend, through the backend's real recall path:
    the kNN list with k = 1000 (tests give every chunk the same vector, so it lists every visible chunk)."""
    from agentsearch import acl

    ix = index.get(backend)
    kw = {}
    if backend == "opensearch":
        async with db.tenant_conn(p.tenant_id) as conn:
            kw["set_ids"] = await acl.visible_set_ids(conn, p)
    r = await ix.recall(p, [], vec or [0.0] * 383 + [1.0], None, 1000, **kw)
    return {h["doc_id"] for h in r.lists[-1]}
