"""TEI clients (embeddings, reranking). Used by ingest and retrieval."""
import httpx

from agentsearch.config import settings

_embed: httpx.AsyncClient | None = None
_rerank: httpx.AsyncClient | None = None
_rerank_fast: httpx.AsyncClient | None = None


def _clients() -> tuple[httpx.AsyncClient, httpx.AsyncClient]:
    global _embed, _rerank
    if _embed is None:
        _embed = httpx.AsyncClient(base_url=settings().tei_embed_url, timeout=60, verify=settings().httpx_verify())
        _rerank = httpx.AsyncClient(base_url=settings().tei_rerank_url, timeout=60, verify=settings().httpx_verify())
    return _embed, _rerank  # type: ignore[return-value]


async def embed(texts: list[str], batch: int = 32) -> list[list[float]]:
    """Normalized embeddings (bge-small, 384-d)."""
    e, _ = _clients()
    out: list[list[float]] = []
    for i in range(0, len(texts), batch):
        r = await e.post("/embed", json={"inputs": texts[i : i + batch], "normalize": True, "truncate": True})
        r.raise_for_status()
        out.extend(r.json())
    return out


def _fast_client() -> httpx.AsyncClient:
    global _rerank_fast
    if _rerank_fast is None:
        _rerank_fast = httpx.AsyncClient(base_url=settings().tei_rerank_fast_url, timeout=60, verify=settings().httpx_verify())
    return _rerank_fast


async def rerank(query: str, texts: list[str], batch: int = 64, model: str = "accurate",
                 timeout: float | None = None) -> list[float]:
    """Relevance score per text, in input order (sigmoid-normalized cross-encoder scores).

    model="accurate": bge-reranker-base (~13 ms/text on CPU). model="fast": ms-marco-MiniLM-L-6 (~2 ms/text).
    timeout: per-request seconds (default: the client's 60 s). Retrieval calls this through
    retrieval.rerank.rerank_bounded, which adds the concurrency gate and the time budget."""
    if not texts:
        return []
    rr = _fast_client() if model == "fast" else _clients()[1]
    scores = [0.0] * len(texts)
    for i in range(0, len(texts), batch):
        part = texts[i : i + batch]
        r = await rr.post("/rerank", json={"query": query, "texts": part, "truncate": True, "raw_scores": False},
                          **({"timeout": timeout} if timeout is not None else {}))
        r.raise_for_status()
        for item in r.json():
            scores[i + item["index"]] = float(item["score"])
    return scores
