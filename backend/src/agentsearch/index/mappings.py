"""OpenSearch index contract (the opensearch ChunkIndex, index/opensearch.py). Monitors are matched in
Postgres (index/monitors.py); an as_monitors_v1 percolator index left by older releases is unused."""
from opensearchpy import AsyncOpenSearch

from agentsearch.config import settings

CHUNKS_V1 = "as_chunks_v1"

_TEXT = {"type": "text", "analyzer": "english"}

CHUNKS_BODY = {
    "settings": {"index": {"knn": True, "number_of_shards": 1, "number_of_replicas": 0}},
    "mappings": {
        "dynamic": "strict",
        "properties": {
            "tenant_id": {"type": "keyword"},
            "doc_id": {"type": "keyword"},
            "chunk_id": {"type": "keyword"},
            "connector_id": {"type": "keyword"},
            "doc_version": {"type": "integer"},
            "ordinal": {"type": "integer"},
            "title": _TEXT,
            "text": _TEXT,
            "uri": {"type": "keyword", "index": False},
            "acl": {"type": "keyword"},  # allow principals of the document's acl_set
            "acl_deny": {"type": "keyword"},  # deny principals
            "acl_set": {"type": "keyword"},  # acl_set id: the search filter is acl_set IN R(u)
            "source_updated_at": {"type": "date"},
            "embedding": {
                "type": "knn_vector",
                "dimension": 384,
                "method": {"name": "hnsw", "space_type": "cosinesimil", "engine": "lucene"},
            },
        },
    },
}

_client: AsyncOpenSearch | None = None


def os_client() -> AsyncOpenSearch:
    global _client
    if _client is None:
        url = settings().opensearch_url
        tls = {"use_ssl": True, "verify_certs": True, **({"ca_certs": str(settings().tls_ca_file)}
                                                          if settings().tls_ca_file else {})} \
            if url.startswith("https://") else {}
        _client = AsyncOpenSearch(hosts=[url], timeout=30, **tls)
    return _client


async def ensure_indices() -> None:
    c = os_client()
    for index, alias, body in ((CHUNKS_V1, settings().chunks_index, CHUNKS_BODY),):
        if not await c.indices.exists(index=index):
            await c.indices.create(index=index, body=body)
        else:  # fields added after the index was created: mapping additions apply in place
            have = (await c.indices.get_mapping(index=index))[index]["mappings"].get("properties", {})
            missing = {k: v for k, v in body["mappings"]["properties"].items() if k not in have}
            if missing:
                await c.indices.put_mapping(index=index, body={"properties": missing})
        if not await c.indices.exists_alias(name=alias):
            await c.indices.put_alias(index=index, name=alias)
    await disable_query_insights()


INSIGHTS_OFF = {f"search.insights.top_queries.{m}.enabled": False for m in ("latency", "cpu", "memory")}


async def disable_query_insights() -> None:
    """OpenSearch's query-insights plugin (on by default in 3.x) copies the bodies of the slowest searches into
    `top_queries-*` indices: our recall queries carry users' search text and principals, a store erasure cannot
    reach (data lifecycle). Turn the recording off; a cluster without the plugin rejects the settings,
    which is fine."""
    try:
        await os_client().cluster.put_settings(body={"persistent": INSIGHTS_OFF})
    except Exception:
        pass
