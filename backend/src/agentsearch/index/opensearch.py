"""OpenSearch ChunkIndex (scale profile): BM25 multi_match + title match + Lucene HNSW kNN, filtered by acl_set ids
R(u) (acl.index_filter). Mapping and client: index/mappings.py."""
from uuid import UUID

from opensearchpy.helpers import async_bulk
from psycopg import AsyncConnection

from agentsearch import acl, db
from agentsearch.config import settings
from agentsearch.index.base import HIT_FIELDS, RECALL_K, TITLE_MSM, Recall
from agentsearch.index.mappings import ensure_indices, os_client
from agentsearch.types import Principal


def os_filter(p: Principal, connector_ids: list[str] | None, set_ids: frozenset[int]) -> list[dict]:
    """Tenant + visibility (acl_set ids R(u), see acl.index_filter) + optional connector scope."""
    f: list[dict] = [{"term": {"tenant_id": str(p.tenant_id)}}, acl.index_filter(p, set_ids)]
    if connector_ids is not None:
        f.append({"terms": {"connector_id": [str(c) for c in connector_ids]}})
    return f


class OpenSearchChunkIndex:
    name = "opensearch"

    async def setup(self) -> dict:
        await ensure_indices()
        return {"backend": self.name, "lexical": "bm25 (opensearch)", "index": settings().chunks_index}

    async def project(self, conn: AsyncConnection, docs: list[tuple[UUID, str]]) -> None:
        actions: list[dict] = []
        prunes: list[tuple[UUID, str, int | None]] = []
        for t, d in docs:
            acts, version = await _doc_actions(conn, t, d)
            actions.extend(acts)
            prunes.append((t, d, version))
        # Index writes happen before the projector commits; idempotent (_id = chunk_id, delete_by_query).
        if actions:
            await async_bulk(os_client(), actions, refresh=True, raise_on_error=True, chunk_size=200)
        for t, d, keep in prunes:
            await _prune(t, d, keep)

    async def recall(self, p: Principal, texts: list[str], vec: list[float], connector_ids: list[str] | None,
                     k: int = RECALL_K, set_ids: frozenset[int] | None = None) -> Recall:
        if set_ids is None:
            async with db.tenant_conn(p.tenant_id) as conn:
                set_ids = await acl.visible_set_ids(conn, p)
        filt = os_filter(p, connector_ids, set_ids)
        index = settings().chunks_index
        body: list[dict] = []
        for t in texts:
            body.append({"index": index})
            body.append({"size": k, "_source": list(HIT_FIELDS), "query": {"bool": {"filter": filt, "must": [
                {"multi_match": {"query": t, "fields": ["title^2", "text"]}}]}}})
            body.append({"index": index})
            body.append({"size": k, "_source": list(HIT_FIELDS), "query": {"bool": {"filter": filt, "must": [
                {"match": {"title": {"query": t, "minimum_should_match": TITLE_MSM}}}]}}})
        body.append({"index": index})
        body.append({"size": k, "_source": list(HIT_FIELDS),
                     "query": {"knn": {"embedding": {"vector": vec, "k": k, "filter": {"bool": {"filter": filt}}}}}})
        res = await os_client().msearch(body=body)
        lists = []
        for r in res["responses"]:
            if "error" in r:
                raise RuntimeError(f"opensearch recall failed: {r['error']}")
            lists.append([h["_source"] for h in r["hits"]["hits"]])
        title_hits = {h["chunk_id"] for hits in lists[1:-1:2] for h in hits}
        return Recall(lists=lists, title_hits=title_hits)

    async def health(self) -> str:
        return str((await os_client().cluster.health())["status"])

    async def drop_tenant(self, tenant_id: UUID | str) -> None:
        await os_client().delete_by_query(index=settings().chunks_index, refresh=True, conflicts="proceed",
                                          body={"query": {"term": {"tenant_id": str(tenant_id)}}})


async def _doc_actions(conn: AsyncConnection, tenant_id: UUID, doc_id: str) -> tuple[list[dict], int | None]:
    """Bulk actions for the document's current state, and the version to keep (None: delete every chunk)."""
    doc = await (await conn.execute(
        "SELECT * FROM document WHERE tenant_id = %s AND id = %s", (tenant_id, doc_id))).fetchone()
    if doc is None or doc["deleted"]:
        return [], None
    # The document's acl_set (kept equal to document_acl by a commit-time trigger). No set: visible to nobody.
    aset = await (await conn.execute(
        "SELECT id, allow, deny FROM acl_set WHERE id = %s", (doc["acl_set_id"],))).fetchone() \
        if doc["acl_set_id"] is not None else None
    principals = list(aset["allow"]) if aset else []
    deny = list(aset["deny"]) if aset else []
    chunks = await (await conn.execute(
        "SELECT chunk_id, ordinal, text, embedding FROM chunk WHERE tenant_id = %s AND doc_id = %s "
        "AND doc_version = %s ORDER BY ordinal", (tenant_id, doc_id, doc["version"]))).fetchall()
    index = settings().chunks_index
    return [{
        "_op_type": "index", "_index": index, "_id": c["chunk_id"],
        "_source": {
            "tenant_id": str(tenant_id), "doc_id": doc_id, "chunk_id": c["chunk_id"],
            "connector_id": str(doc["connector_id"]), "doc_version": doc["version"],
            "ordinal": c["ordinal"], "title": doc["title"], "text": c["text"], "uri": doc["uri"],
            "acl": principals, "acl_deny": deny, "acl_set": str(aset["id"]) if aset else "none",
            "source_updated_at": doc["source_updated_at"].isoformat() if doc["source_updated_at"] else None,
            "embedding": [float(x) for x in c["embedding"]],
        },
    } for c in chunks], doc["version"]


async def _prune(tenant_id: UUID, doc_id: str, keep_version: int | None) -> None:
    must: list[dict] = [{"term": {"tenant_id": str(tenant_id)}}, {"term": {"doc_id": doc_id}}]
    q: dict = {"bool": {"filter": must}}
    if keep_version is not None:
        q["bool"]["must_not"] = [{"term": {"doc_version": keep_version}}]
    await os_client().delete_by_query(index=settings().chunks_index, body={"query": q},
                                      conflicts="proceed", refresh=True)
