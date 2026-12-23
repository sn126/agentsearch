"""Chunk index scale benchmark: recall latency of each backend at a given chunk count, plus the time to
build each index. No LLM ($0); TEI is used only to embed the queries.

    python -m agentsearch.evals.indexbench --chunks 2000,100000 [--backends opensearch,pg-bm25,pg-tsvector]
        [--repeat 3] [--out ../evals/results/indexbench-<ts>.json]

Synthetic but realistic data, generated from the real eval corpora (evals/company + evals/corpus) once embedded:
each synthetic chunk takes the text of a real chunk with sentences shuffled in from other chunks, and an embedding
that is the real chunk's embedding plus Gaussian noise (renormalised), so vectors are clustered like real
documents rather than uniform. 10 chunks per document; documents get one of 24 ACLs (allow groups, some with a
deny), so a typical user can read about half of the corpus. Queries are the eval questions (company + legacy),
asked as a user in 6 of the 12 groups. Reported per backend: p50/p95/max of one recall() call (all lists: lexical,
title, kNN; k = 50) and of a fast-mode search(); plus Postgres backfill time (`index backfill` path) and OpenSearch
projection time for the corpus.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

from agentsearch import cli, db, index, tei
from agentsearch.auth import principal_for_user
from agentsearch.config import settings
from agentsearch.evals import metrics as M
from agentsearch.evals import retrieval as R
from agentsearch.index import backfill, pg
from agentsearch.ingest.chunker import chunk_text
from agentsearch.retrieval import excerpts as ex
from agentsearch.retrieval.search import search
from agentsearch.types import SearchRequest

REPO = Path(__file__).resolve().parents[4]
GROUPS = [f"g{i}" for i in range(12)]
CHUNKS_PER_DOC = 10


def _acls(rnd: random.Random) -> list[tuple[list[str], list[str]]]:
    out = []
    for i in range(24):
        allow = [f"group:{g}" for g in rnd.sample(GROUPS, rnd.randint(1, 4))]
        deny = [f"group:{rnd.choice(GROUPS)}"] if i % 6 == 5 else []
        out.append((allow, [d for d in deny if d not in allow]))
    return out


async def _seed_pool() -> list[tuple[str, str, list[float]]]:
    """(title, chunk text, embedding) of every chunk of both eval corpora, embedded once with TEI."""
    texts: list[tuple[str, str]] = []
    for root in (R.DRIVE, R.CORPUS):
        from agentsearch.connectors.runner import run_op
        recs = await run_op("files", "read", {"config": {"root": str(root.resolve())}, "max_records": 100_000},
                            timeout=600)
        for r in recs:
            if r.get("type") == "record":
                for piece in chunk_text(r["doc"]["text"]):
                    texts.append((r["doc"]["title"], piece))
    vecs: list[list[float]] = []
    for i in range(0, len(texts), 32):
        vecs.extend(await tei.embed([t for _, t in texts[i:i + 32]], batch=32))
    return [(t, x, v) for (t, x), v in zip(texts, vecs)]


def _noisy(v: list[float], rnd: random.Random, sigma: float = 0.02) -> list[float]:
    w = [x + rnd.gauss(0, sigma) for x in v]
    n = sum(x * x for x in w) ** 0.5
    return [x / n for x in w]


async def generate(tenant: str, n_chunks: int, pool: list, seed: int = 7) -> dict:
    rnd = random.Random(seed)
    info = await cli.bootstrap(tenant, "bench@bench.test", rnd.sample(GROUPS, 6), "member")
    tid = info["tenant_id"]
    acls = _acls(rnd)
    sentences = [s for _, t, _ in pool for s in ex.split_sentences(t)]
    async with db.tenant_conn(tid) as conn:
        cid = (await (await conn.execute(
            "INSERT INTO connector (tenant_id, kind, name) VALUES (%s, 'files', 'bench') RETURNING id",
            (tid,))).fetchone())["id"]
    t0 = time.monotonic()
    n_docs = max(1, n_chunks // CHUNKS_PER_DOC)
    for d0 in range(0, n_docs, 200):
        async with db.system_conn() as conn:
            docs, chunks, acl_rows = [], [], []
            for d in range(d0, min(n_docs, d0 + 200)):
                did = f"{cid}:bench/{d:07d}.md"
                base = rnd.randrange(len(pool))
                title = f"{pool[base][0]} #{d}"
                docs.append((tid, did, cid, f"bench/{d:07d}.md", title, f"h{d}"))
                allow, deny = acls[d % len(acls)]
                acl_rows += [(tid, did, p, "allow") for p in allow] + [(tid, did, p, "deny") for p in deny]
                for o in range(CHUNKS_PER_DOC):
                    src = pool[(base + o) % len(pool)]
                    text = " ".join([src[1], *rnd.sample(sentences, 2)])
                    chunks.append((tid, did, o, f"{did}#1#{o}", text, _noisy(src[2], rnd)))
            async with conn.cursor() as cur:
                await cur.executemany(
                    "INSERT INTO document (tenant_id, id, connector_id, source_id, title, version, content_hash) "
                    "VALUES (%s, %s, %s, %s, %s, 1, %s)", docs)
                await cur.executemany(
                    "INSERT INTO chunk (tenant_id, doc_id, doc_version, ordinal, chunk_id, text, embedding) "
                    "VALUES (%s, %s, 1, %s, %s, %s, %s)", chunks)
                await cur.executemany(
                    "INSERT INTO document_acl (tenant_id, doc_id, principal, effect) VALUES (%s, %s, %s, %s)",
                    acl_rows)
            await conn.execute("SET CONSTRAINTS ALL IMMEDIATE")
            await conn.execute("UPDATE outbox SET processed_at = now() WHERE tenant_id = %s AND processed_at IS NULL",
                               (tid,))
    return {"tenant_id": tid, "user_id": info["user_id"], "connector_id": str(cid), "documents": n_docs,
            "chunks": n_docs * CHUNKS_PER_DOC, "generate_s": round(time.monotonic() - t0, 1)}


async def build(setup: dict, backends: list[str]) -> dict:
    out = {}
    tid = setup["tenant_id"]
    if any(b.startswith("pg") for b in backends):
        t0 = time.monotonic()
        rep = await backfill.backfill_index(tid, batch=500)
        out["postgres_backfill_s"] = round(time.monotonic() - t0, 1)
        out["postgres_backfill"] = rep
    if "opensearch" in backends:
        ix = index.get("opensearch")
        await ix.setup()
        t0 = time.monotonic()
        last = ""
        while True:
            async with db.system_conn() as conn:
                rows = await (await conn.execute(
                    "SELECT tenant_id, id FROM document WHERE tenant_id = %s AND id > %s ORDER BY id LIMIT 500",
                    (tid, last))).fetchall()
                if not rows:
                    break
                await ix.project(conn, [(r["tenant_id"], r["id"]) for r in rows])
                last = rows[-1]["id"]
        out["opensearch_project_s"] = round(time.monotonic() - t0, 1)
    return out


async def measure(setup: dict, backend: str, questions: list[str], vecs: list[list[float]], repeat: int) -> dict:
    name, lexical = R.BACKENDS[backend]
    s = settings()
    s.search_backend, s.pg_lexical = name, lexical
    pg.reset_probe()
    p = await principal_for_user(uuid.UUID(setup["tenant_id"]), uuid.UUID(setup["user_id"]))
    ix = index.get(name)
    rec, srch, hits = [], [], []
    for _ in range(repeat):
        for q, v in zip(questions, vecs):
            t0 = time.perf_counter()
            r = await ix.recall(p, [q], v, None, 50)
            rec.append((time.perf_counter() - t0) * 1000)
            hits.append(sum(len(x) for x in r.lists))
            t0 = time.perf_counter()
            await search(p, SearchRequest(objective=q, mode="fast", max_results=10))
            srch.append((time.perf_counter() - t0) * 1000)
    return {"recall_ms": {"p50": round(M.percentile(rec, 50), 1), "p95": round(M.percentile(rec, 95), 1),
                          "max": round(max(rec), 1)},
            "search_fast_ms": {"p50": round(M.percentile(srch, 50), 1), "p95": round(M.percentile(srch, 95), 1)},
            "hits_per_recall": round(sum(hits) / len(hits), 1), "n": len(rec)}


async def amain(a: argparse.Namespace) -> int:
    backends = a.backends.split(",")
    s = settings()
    s.index_backends = ",".join(sorted({R.BACKENDS[b][0] for b in backends}))
    questions = [q["question"] for suite in (R.Company(), R.Legacy()) for q in suite.questions()]
    results: dict = {"started_at": datetime.now(UTC).isoformat(), "backends": backends, "sizes": {}}
    try:
        pool = await _seed_pool()
        vecs = []
        for i in range(0, len(questions), 32):
            vecs.extend(await tei.embed(questions[i:i + 32], batch=32))
        results["seed_pool_chunks"] = len(pool)
        for n in [int(x) for x in a.chunks.split(",")]:
            tenant = f"bench-index-{n}-{uuid.uuid4().hex[:6]}"
            setup = await generate(tenant, n, pool)
            try:
                res = {k: setup[k] for k in ("documents", "chunks", "generate_s")}
                res["build"] = await build(setup, backends)
                async with db.system_conn() as conn:
                    await conn.execute("ANALYZE chunk_index")
                res["backends"] = {b: await measure(setup, b, questions, vecs, a.repeat) for b in backends}
                results["sizes"][str(n)] = res
                print(json.dumps({str(n): res}, indent=1), flush=True)
            finally:
                if not a.keep:
                    await R.cleanup(tenant, setup["tenant_id"])
    finally:
        await db.close_pools()
        if "opensearch" in backends:
            from agentsearch.index.mappings import os_client
            await os_client().close()
    out = Path(a.out or REPO / "evals" / "results" / f"indexbench-{datetime.now(UTC):%Y%m%dT%H%M%SZ}.json")
    out.write_text(json.dumps(results, indent=1))
    print(f"results: {out}")
    return 0


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="agentsearch.evals.indexbench", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--chunks", default="2000,100000", help="corpus sizes in chunks")
    ap.add_argument("--backends", default="opensearch,pg-bm25,pg-tsvector")
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("--out", default=None)
    raise SystemExit(asyncio.run(amain(ap.parse_args(argv))))


if __name__ == "__main__":
    main()
