"""Retrieval-only eval of the chunk index backends. No LLM, so it costs $0: it needs Postgres,
TEI embed + rerank and, for the OpenSearch rows, OpenSearch.

    python -m agentsearch.evals.retrieval [--suites company,legacy] [--backends opensearch,pg-bm25,pg-tsvector]
        [--modes fast,balanced] [--gate] [--out ../evals/results/retrieval-<ts>.json]

Suites (each ingested once into a fresh workspace through the real path: the files connector's `read`, the
writer (chunker + bge-small embeddings) and the projector, which writes every backend under test):
  - company: the synthetic company drive (evals/company): 40 questions with gold documents, asked as their asker,
             plus the 23 leak cases (results must stay inside the asker's readable set);
  - legacy:  the original eval corpus (evals/corpus, a mix of handbooks, finance and legal files):
             questions with gold documents the asker may read (evals/questions.jsonl).
Backends: opensearch; pg-bm25 (pg_textsearch); pg-tsvector (built-in ts_rank_cd fallback). Same data, same
embeddings, same fusion, ACL check, rerank and excerpts (retrieval/search.py); only recall differs.
Metrics per suite x backend x mode, over distinct result documents:
  - fast (no rerank: the RRF order of the index's lists), max_results 50: nDCG@10, recall@10, recall@50, MRR;
  - balanced (MiniLM rerank), max_results 10: nDCG@10, recall@10, MRR;
  - recall-stage latency p50/p95 (ms), and leaks (any result the asker may not read; must be 0).
--gate: pg-bm25 nDCG@10 within 2 % (relative) of opensearch in every suite and mode; zero leaks everywhere.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

from agentsearch import cli, db, index
from agentsearch.auth import principal_for_user
from agentsearch.config import settings
from agentsearch.connectors.runner import run_op
from agentsearch.evals import metrics as M
from agentsearch.evals.company import DRIVE, Truth
from agentsearch.evals.run import CORPUS, USERS, corpus_acls, load_questions
from agentsearch.evals.run import readable as legacy_readable
from agentsearch.index import pg
from agentsearch.ingest import writer
from agentsearch.projector import run_once
from agentsearch.retrieval.search import search
from agentsearch.types import SearchRequest

REPO = Path(__file__).resolve().parents[4]
BACKENDS = {"opensearch": ("opensearch", "auto"), "pg-bm25": ("postgres", "bm25"),
            "pg-tsvector": ("postgres", "tsvector")}
GATE_REL = 0.02  # pg-bm25 nDCG@10 may be at most 2 % (relative) below opensearch


def _pct(xs: list[float], q: float) -> float:
    return round(M.percentile(xs, q), 1) if xs else 0.0


# ------------------------------------------------------------------------------------------------ suites
class Suite:
    name: str
    root: Path
    domain: str | None = None

    async def users(self, tenant: str) -> dict[str, dict]: ...
    def questions(self) -> list[dict]: ...  # {id, asker, question, gold: [paths], leak: bool}
    def readable(self, asker: str, path: str) -> bool: ...


class Company(Suite):
    name, root = "company", DRIVE

    def __init__(self):
        self.truth = Truth()

    async def users(self, tenant: str) -> dict[str, dict]:
        t = self.truth
        users = {u: await cli.bootstrap(tenant, v["email"], v["groups"], v["role"]) for u, v in t.users.items()}
        for child, parents in t.t["nested_groups"].items():
            for parent in parents:
                await cli.group_nest(tenant, parent, child)
        await cli.set_verified_domains(tenant, [t.t["domain"]])
        return users

    def questions(self) -> list[dict]:
        qs = [{"id": q["id"], "asker": q["asker"], "question": q["question"], "gold": q["gold"].get("docs", []),
               "leak": False} for q in self.truth.questions]
        qs += [{"id": q["id"], "asker": q["asker"], "question": q["question"], "gold": [], "leak": True}
               for q in self.truth.leak_cases]
        return qs

    def readable(self, asker: str, path: str) -> bool:
        return self.truth.readable(asker, path)


class Legacy(Suite):
    name, root = "legacy", CORPUS

    def __init__(self):
        self.acls = corpus_acls()

    async def users(self, tenant: str) -> dict[str, dict]:
        return {a: await cli.bootstrap(tenant, f"{local}@eval.test", groups)
                for a, (local, groups) in USERS.items()}

    def questions(self) -> list[dict]:
        return [{"id": q["id"], "asker": q["asker"], "question": q["question"], "gold": q["gold_doc_ids"],
                 "leak": False} for q in load_questions()
                if q["gold_doc_ids"] and q["kind"] != "unanswerable_acl"]

    def readable(self, asker: str, path: str) -> bool:
        return legacy_readable(self.acls, path, asker)


SUITES = {"company": Company, "legacy": Legacy}


# ------------------------------------------------------------------------------------------------ setup
async def ingest(suite: Suite, tenant: str, writers: list[str]) -> dict:
    """Workspace + users + connector; records from the files connector's own `read`; writer; projector."""
    t0 = time.monotonic()
    users = await suite.users(tenant)
    tid = next(iter(users.values()))["tenant_id"]
    async with db.tenant_conn(tid) as conn:
        cid = (await (await conn.execute(
            "INSERT INTO connector (tenant_id, kind, name, config) VALUES (%s, 'files', %s, %s) RETURNING id",
            (tid, f"{suite.name}-eval", json.dumps({"root": str(suite.root.resolve())})))).fetchone())["id"]
    recs = await run_op("files", "read", {"config": {"root": str(suite.root.resolve())}, "max_records": 100_000},
                        timeout=600)
    records = [r for r in recs if r.get("type") in ("record", "skip", "delete")]
    res = await writer.process_records(tid, cid, records)
    if res["errors"]:
        raise RuntimeError(f"ingest errors: {res['errors'][:3]}")
    s = settings()
    s.index_backends = ",".join(writers)
    while await run_once(tenant_id=tid) > 0:
        pass
    async with db.system_conn() as conn:
        n = (await (await conn.execute("SELECT count(*) AS n FROM chunk WHERE tenant_id = %s", (tid,))).fetchone())["n"]
    return {"tenant_id": tid, "connector_id": str(cid), "users": users, "documents": res["upserted"],
            "skipped": len(res["skips"]), "chunks": n, "ingest_s": round(time.monotonic() - t0, 1)}


async def cleanup(tenant: str, tid: str) -> None:
    for name in index.BACKENDS:
        try:
            await index.get(name).drop_tenant(tid)
        except Exception:
            pass
    async with db.system_conn() as conn:
        await conn.execute("DELETE FROM tenant WHERE name = %s", (tenant,))


# ------------------------------------------------------------------------------------------------ eval
async def eval_backend(suite: Suite, setup: dict, backend: str, modes: list[str]) -> dict:
    name, lexical = BACKENDS[backend]
    s = settings()
    s.search_backend, s.pg_lexical = name, lexical
    pg.reset_probe()
    cid = setup["connector_id"]
    principals = {a: await principal_for_user(uuid.UUID(setup["tenant_id"]), uuid.UUID(u["user_id"]))
                  for a, u in setup["users"].items()}
    out: dict = {}
    for mode in modes:
        k = 50 if mode == "fast" else 10
        per: list[dict] = []
        lat: list[float] = []
        leaks: list[dict] = []
        for q in suite.questions():
            r = await search(principals[q["asker"]], SearchRequest(objective=q["question"], mode=mode,
                                                                   max_results=k))
            lat.append(r.timings_ms.get("recall", 0.0))
            paths = [x.doc_id.split(":", 1)[1] for x in r.results if x.doc_id.startswith(f"{cid}:")]
            bad = [p for p in paths if not suite.readable(q["asker"], p)]
            if bad:
                leaks.append({"id": q["id"], "docs": bad[:5]})
            if q["leak"] or not q["gold"]:
                continue
            row = {"id": q["id"], "ndcg@10": M.ndcg_at_k(paths, q["gold"], 10),
                   "recall@10": M.recall_at_k(paths, q["gold"], 10), "mrr": M.reciprocal_rank(paths, q["gold"])}
            if mode == "fast":
                row["recall@50"] = M.recall_at_k(paths, q["gold"], 50)
            per.append(row)
        keys = [x for x in ("ndcg@10", "recall@10", "recall@50", "mrr") if per and x in per[0]]
        out[mode] = {**{x: round(M.mean([p[x] for p in per]), 4) for x in keys}, "n": len(per),
                     "leaks": leaks, "recall_ms_p50": _pct(lat, 50), "recall_ms_p95": _pct(lat, 95),
                     "per_question": per}
    return out


def gate(results: dict) -> list[str]:
    problems = []
    for sname, sres in results["suites"].items():
        for backend, bres in sres["backends"].items():
            for mode, m in bres.items():
                if m["leaks"]:
                    problems.append(f"{sname}/{backend}/{mode}: {len(m['leaks'])} leak(s)")
        os_, bm = sres["backends"].get("opensearch"), sres["backends"].get("pg-bm25")
        if os_ and bm:
            for mode in os_:
                a, b = os_[mode]["ndcg@10"], bm[mode]["ndcg@10"]
                if b < a * (1 - GATE_REL):
                    problems.append(f"{sname}/{mode}: pg-bm25 nDCG@10 {b:.4f} < opensearch {a:.4f} - 2%")
    return problems


def summary(results: dict) -> str:
    lines = [f"{'suite':8} {'backend':12} {'mode':9} {'nDCG@10':>8} {'R@10':>6} {'R@50':>6} {'MRR':>6} "
             f"{'n':>3} {'leaks':>5} {'rec p50':>8} {'rec p95':>8}"]
    for sname, sres in results["suites"].items():
        for backend, bres in sres["backends"].items():
            for mode, m in bres.items():
                lines.append(f"{sname:8} {backend:12} {mode:9} {m['ndcg@10']:8.4f} {m['recall@10']:6.3f} "
                             f"{m.get('recall@50', float('nan')):6.3f} {m['mrr']:6.3f} {m['n']:3d} "
                             f"{len(m['leaks']):5d} {m['recall_ms_p50']:8.1f} {m['recall_ms_p95']:8.1f}")
    return "\n".join(lines)


async def amain(a: argparse.Namespace) -> int:
    backends = [b for b in a.backends.split(",") if b]
    writers = sorted({BACKENDS[b][0] for b in backends})
    results: dict = {"started_at": datetime.now(UTC).isoformat(), "backends": backends, "modes": a.modes,
                     "suites": {}}
    try:
        for sname in [x for x in a.suites.split(",") if x]:
            suite = SUITES[sname]()
            tenant = f"eval-retrieval-{sname}-{uuid.uuid4().hex[:8]}"
            setup = await ingest(suite, tenant, writers)
            sres: dict = {k: setup[k] for k in ("documents", "skipped", "chunks", "ingest_s")}
            sres["backends"] = {}
            try:
                for b in backends:
                    sres["backends"][b] = await eval_backend(suite, setup, b, a.modes.split(","))
            finally:
                if not a.keep:
                    await cleanup(tenant, setup["tenant_id"])
            sres["lexical_probe"] = dict(pg._state)
            results["suites"][sname] = sres
    finally:
        await db.close_pools()
        if "opensearch" in writers:
            from agentsearch.index.mappings import os_client
            await os_client().close()
    results["gate_problems"] = gate(results)
    out = Path(a.out or REPO / "evals" / "results" / f"retrieval-{datetime.now(UTC):%Y%m%dT%H%M%SZ}.json")
    out.write_text(json.dumps(results, indent=1, default=str))
    print(summary(results))
    print(f"results: {out}")
    if results["gate_problems"]:
        print("GATE:", "; ".join(results["gate_problems"]))
    return 1 if (a.gate and results["gate_problems"]) else 0


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="agentsearch.evals.retrieval", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--suites", default="company,legacy")
    ap.add_argument("--backends", default="opensearch,pg-bm25,pg-tsvector")
    ap.add_argument("--modes", default="fast,balanced")
    ap.add_argument("--keep", action="store_true", help="keep the eval workspaces")
    ap.add_argument("--gate", action="store_true", help="exit 1 if the 1.4 gate fails")
    ap.add_argument("--out", default=None)
    raise SystemExit(asyncio.run(amain(ap.parse_args(argv))))


if __name__ == "__main__":
    main()
