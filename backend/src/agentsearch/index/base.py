"""ChunkIndex: the search projection of current chunks behind one interface.

Backends: `postgres` (pgvector halfvec HNSW + pg_textsearch BM25 or tsvector, index/pg.py; the default) and
`opensearch` (index/opensearch.py; the scale profile). Facts, ACLs and identity stay in Postgres in every profile.

Contract shared by both backends:
- `project(conn, docs)` writes the *current* state of each (tenant_id, doc_id) read through the projector's
  system connection: chunks of the current version with the document's acl_set, or nothing if the document is
  deleted or gone. Idempotent; runs before the outbox rows are marked processed.
- `recall(p, texts, vec, connector_ids, k)` returns ranked hit lists for RRF: per query text a lexical list over
  title + text and a title-match list, then one kNN list on `vec`. Every hit is a dict with HIT_FIELDS, restricted
  to p's tenant and its visible acl_sets R(u) (acl.visible_set_ids; deny wins). search() still re-checks every hit
  against Postgres (acl.readable_docs), so a stale projection can only narrow results, never leak.
"""
from dataclasses import dataclass, field
from typing import Protocol
from uuid import UUID

from psycopg import AsyncConnection

from agentsearch.types import Principal

HIT_FIELDS = ("tenant_id", "doc_id", "doc_version", "chunk_id", "ordinal", "title", "text", "uri",
              "connector_id", "source_updated_at")  # source_updated_at: ISO-8601 string or None
RECALL_K = 50
# Title matches: a title matches a query text when its stemmed terms cover all query terms up to
# two terms, else 75 % of them (OpenSearch minimum_should_match "2<75%").
TITLE_MSM = "2<75%"


def title_terms_needed(n: int) -> int:
    """How many of n analysed query terms a title must contain (the "2<75%" rule; rounded down, at least 1)."""
    return n if n <= 2 else max(1, (n * 75) // 100)


@dataclass
class Recall:
    lists: list[list[dict]]  # ranked hit lists in RRF order: per text (lexical, title), then kNN
    title_hits: set[str] = field(default_factory=set)  # chunk ids whose title matched some query text


class ChunkIndex(Protocol):
    name: str

    async def setup(self) -> dict:
        """Create/verify what the backend needs and return what it found (reported at startup)."""
        ...

    async def project(self, conn: AsyncConnection, docs: list[tuple[UUID, str]]) -> None:
        ...

    async def recall(self, p: Principal, texts: list[str], vec: list[float], connector_ids: list[str] | None,
                     k: int = RECALL_K, set_ids: frozenset[int] | None = None) -> Recall:
        """set_ids: R(u) from acl.visible_set_ids when the caller already has it (computed otherwise)."""
        ...

    async def health(self) -> str:
        ...

    async def drop_tenant(self, tenant_id: UUID | str) -> None:
        """Remove a tenant's projection (tests, tenant deletion)."""
        ...
