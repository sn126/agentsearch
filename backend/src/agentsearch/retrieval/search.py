"""search() pipeline: recall -> RRF -> authoritative ACL check -> rerank -> excerpts."""
import asyncio
import time
from datetime import datetime

from agentsearch import acl, db, tei
from agentsearch import index as chunk_index
from agentsearch.index.base import HIT_FIELDS, RECALL_K, TITLE_MSM  # noqa: F401  (re-exported)
from agentsearch.index.mappings import CHUNKS_V1
from agentsearch.index.opensearch import os_filter
from agentsearch.index.pg import GENERATION as PG_GENERATION
from agentsearch.retrieval import excerpts as ex
from agentsearch.retrieval import rerank as rr
from agentsearch.sourceinfo import web_url
from agentsearch.types import Principal, SearchRequest, SearchResponse, SearchResult

# How many chunks/sentences are reranked and by which cross-encoder ("fast" = MiniLM-L6, "accurate" =
# bge-reranker-base) is set per AS_RERANK_PROFILE in retrieval/rerank.py (PROFILES).
CHUNK_STAGE_SHARE = 0.6  # the chunk rerank may use at most this share of the call's rerank budget
# Title matches. A title "matches" a query text when its english-analyzed (stemmed) terms cover
# most of the query's terms: all of them up to two terms, else 75%. Matching chunks get their own BM25 recall
# list (an RRF vote) and, after cross-encoding, TITLE_BONUS on top of the 0..1 cross-encoder score, so a
# document named after what is asked for ranks above documents that merely mention it.
TITLE_BONUS = 1.0  # = the cross-encoder range: title matches rank first, ordered by cross-encoder score
SRC_FIELDS = list(HIT_FIELDS)


def _filter(p: Principal, connector_ids: list[str] | None, set_ids: frozenset[int]) -> list[dict]:
    """OpenSearch filter: tenant + visibility (acl_set ids R(u)) + optional connector scope (index/opensearch.py)."""
    return os_filter(p, connector_ids, set_ids)


async def _recall(p: Principal, req: SearchRequest, backend: str | None = None) -> tuple[list[list[dict]], set[str]]:
    """Ranked hit lists from the chunk index (AS_SEARCH_BACKEND unless `backend` is given): per query text
    (queries + objective) a lexical list over title and text and a title-match list, then kNN on the objective.
    Also returns the chunk ids whose title matched a query text. Hits are dicts with index.base.HIT_FIELDS."""
    texts = list(dict.fromkeys([*req.queries, req.objective]))
    ix = chunk_index.get(backend)

    async def sets() -> frozenset[int]:  # R(u), the visibility filter of both backends
        async with db.tenant_conn(p.tenant_id) as conn:
            return await acl.visible_set_ids(conn, p)

    vecs, set_ids = await asyncio.gather(tei.embed([req.objective]), sets())  # R(u) overlaps the embedding
    r = await ix.recall(p, texts, vecs[0], req.connector_ids, RECALL_K, set_ids=set_ids)
    return r.lists, r.title_hits


def _rerank_text(s: dict, title_hit: bool) -> str:
    """What the cross-encoder sees for a chunk: its text, preceded by the document title when the title matched
    a query text (so "Invoice INV-7" is judged as an invoice). Other chunks are scored on their text alone:
    prefixing every title shifted unrelated rankings in the evals."""
    title = (s.get("title") or "").strip()
    return f"{title}\n\n{s['text']}" if title and title_hit else s["text"]


async def search(p: Principal, req: SearchRequest, *, backend: str | None = None) -> SearchResponse:
    """`backend` overrides AS_SEARCH_BACKEND (the retrieval eval compares backends on the same data)."""
    t_all = time.perf_counter()
    timings: dict[str, float] = {}
    stats = {"acl_dropped": 0, "stale_dropped": 0, "candidates": 0, "reranked": 0, "rerank_fallback": 0}
    prof = rr.profile()

    def lap(name: str, t0: float) -> float:
        timings[name] = round((time.perf_counter() - t0) * 1000, 2)
        return time.perf_counter()

    # 1. recall + RRF
    t = time.perf_counter()
    lists, title_hits = await _recall(p, req, backend)
    src: dict[str, dict] = {}
    for hits in lists:
        for h in hits:
            src.setdefault(h["chunk_id"], h)
    fused = ex.rrf([[h["chunk_id"] for h in hits] for hits in lists])
    rrf_score = dict(fused)
    kept = ex.cap_per_doc([(cid, src[cid]["doc_id"]) for cid, _ in fused])
    stats["candidates"] = len(kept)
    t = lap("recall", t)

    # 2. authoritative check
    doc_ids = list(dict.fromkeys(src[c]["doc_id"] for c in kept))
    async with db.tenant_conn(p.tenant_id) as conn:
        readable = await acl.readable_docs(conn, p, doc_ids)
    acl_dropped = {d for d in doc_ids if d not in readable}
    final_chunks = []
    stale_docs: set[str] = set()
    for c in kept:
        s = src[c]
        if s["doc_id"] in acl_dropped:
            continue
        if s["doc_version"] != readable[s["doc_id"]]:
            stale_docs.add(s["doc_id"])
            continue
        final_chunks.append(c)
    # a doc counts as stale-dropped only if none of its chunks survived
    stale_docs -= {src[c]["doc_id"] for c in final_chunks}
    stats["acl_dropped"], stats["stale_dropped"] = len(acl_dropped), len(stale_docs)
    t = lap("acl_check", t)

    # 3. rerank (balanced/deep); doc score = best chunk score. Bounded by the call's rerank budget: chunks the
    # cross-encoder did not get to keep their retrieval (RRF) order below the scored ones.
    chunk_score = {c: rrf_score[c] for c in final_chunks}
    deadline = rr.Deadline.after(rr.budget_s(req.mode))
    if req.mode != "fast" and final_chunks:
        top = final_chunks[:prof["chunks"][req.mode]]
        o = await rr.rerank_bounded(req.objective, [_rerank_text(src[c], c in title_hits) for c in top],
                                    model=prof["chunk_model"][req.mode], batch=rr.CHUNK_BATCH,
                                    deadline=deadline.sooner(rr.budget_s(req.mode) * CHUNK_STAGE_SHARE))
        stats["reranked"] += o.scored
        stats["rerank_fallback"] += o.unscored
        if o.scored:
            chunk_score = {c: sc + (TITLE_BONUS if c in title_hits else 0.0)
                           for c, sc in zip(top, rr.fill_in_order(o.scores))}
            final_chunks = sorted(top, key=lambda c: -chunk_score[c])
        else:  # nothing scored: plain retrieval order, as in fast mode
            final_chunks = top
    t = lap("rerank", t)
    by_doc: dict[str, list[str]] = {}
    for c in final_chunks:
        by_doc.setdefault(src[c]["doc_id"], []).append(c)
    ranked_docs = sorted(by_doc, key=lambda d: -max(chunk_score[c] for c in by_doc[d]))[: req.max_results]

    # 4. excerpts
    budget = ex.BUDGETS[req.mode]
    lex_query = " ".join([req.objective, *req.queries])
    doc_sents: dict[str, list[str]] = {}
    for d in ranked_docs:
        # all sentences of the doc's retrieved chunks, in document order; for reranked modes keep the
        # lexically most promising ones so cross-encoder cost stays bounded
        sents = [(src[c]["ordinal"], i, sent) for c in by_doc[d]
                 for i, sent in enumerate(ex.split_sentences(src[c]["text"]))]
        sents.sort(key=lambda t: (t[0], t[1]))
        flat_sents = ex.dedupe([t[2] for t in sents])
        cap = prof["sentences"].get(req.mode)
        if cap:
            flat_sents = [flat_sents[i] for i in ex.lexical_prefilter(flat_sents, lex_query, cap)]
        doc_sents[d] = flat_sents
    texts: dict[str, str] = {}
    if req.mode == "fast":
        for d in ranked_docs:
            texts[d] = ex.select_first(doc_sents[d], budget)
    else:
        # best documents first, so a budget cut-off leaves only the tail docs on lexical excerpts
        flat = [(d, i, s) for d in ranked_docs for i, s in enumerate(doc_sents[d])]
        o = await rr.rerank_bounded(req.objective, [s for _, _, s in flat], model=prof["sentence_model"][req.mode],
                                    batch=rr.SENTENCE_BATCH, deadline=deadline)
        stats["reranked"] += o.scored
        stats["rerank_fallback"] += o.unscored
        scores = rr.fill_with(o.scores, ex.lexical_scores([s for _, _, s in flat], lex_query))
        per: dict[str, list[float]] = {d: [] for d in ranked_docs}
        for (d, _, _), sc in zip(flat, scores):
            per[d].append(sc)
        for d in ranked_docs:
            texts[d] = ex.select_top(doc_sents[d], per[d], budget)
    lap("excerpts", t)

    results = []
    for d in ranked_docs:
        first = src[by_doc[d][0]]
        sua = first.get("source_updated_at")
        results.append(SearchResult(
            doc_id=d, doc_version=first["doc_version"],
            chunk_ids=sorted(by_doc[d], key=lambda c: src[c]["ordinal"]),
            title=first.get("title") or "", uri=web_url(first.get("uri")), excerpt=texts[d],
            score=float(max(chunk_score[c] for c in by_doc[d])),
            source_updated_at=datetime.fromisoformat(sua) if sua else None,
        ))
    timings["total"] = round((time.perf_counter() - t_all) * 1000, 2)
    return SearchResponse(results=results, mode=req.mode, timings_ms=timings, stats=stats,
                          index_generation=CHUNKS_V1 if chunk_index.get(backend).name == "opensearch"
                          else PG_GENERATION)
