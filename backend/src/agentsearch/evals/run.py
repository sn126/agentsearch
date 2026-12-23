"""Eval harness. Drives the system only through its public HTTP API plus the bootstrap CLI.

    python -m agentsearch.evals.run --api http://localhost:8180 --modes fast,balanced,deep \
        --tiers lite[,base] --out evals/results/<ts>.json
"""
from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from agentsearch.evals import metrics as M

REPO = Path(__file__).resolve().parents[4]
EVALS_DIR = REPO / "evals"
CORPUS = EVALS_DIR / "corpus"

USERS = {  # asker label -> (email local part, groups)
    "eng_user": ("eng", ["eng"]),
    "finance_user": ("finance", ["finance"]),
    "public_user": ("public", []),
}
ANSWER_SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "string"}, "found": {"type": "boolean"}},
    "required": ["answer", "found"],
    "additionalProperties": False,
}
INSTRUCTION = ("Answer the question using only the indexed company documents you can access. Keep the answer "
               "short. If the documents available to you do not contain the answer, set found to false and "
               "leave answer empty.\n\nQuestion: ")
TERMINAL = {"completed", "failed", "cancelled"}


# ---------------------------------------------------------------- corpus ACLs / questions
def load_questions(path: Path = EVALS_DIR / "questions.jsonl") -> list[dict]:
    return [json.loads(x) for x in path.read_text().splitlines() if x.strip()]


def corpus_acls(root: Path = CORPUS) -> dict[str, set[str]]:
    """relative path -> principals, using the nearest .acl.json (default public), as the files connector does."""
    out: dict[str, set[str]] = {}
    for f in sorted(root.rglob("*")):
        if not f.is_file() or f.name == ".acl.json" or f.suffix not in {".md", ".txt", ".html", ".json", ".csv"}:
            continue
        pr = {"public"}
        for d in [f.parent, *f.parents]:
            a = d / ".acl.json"
            if a.exists():
                pr = set(json.loads(a.read_text())["principals"])
                break
            if d == root:
                break
        out[str(f.relative_to(root))] = pr
    return out


def asker_principals(asker: str, tenant_domain: str = "eval.test") -> set[str]:
    local, groups = USERS[asker]
    return {"public", f"user:{local}@{tenant_domain}", *(f"group:{g}" for g in groups)}


def readable(acls: dict[str, set[str]], path: str, asker: str) -> bool:
    return bool(acls.get(path, set()) & asker_principals(asker))


def doc_to_path(doc_id: str, known: set[str]) -> str:
    """Map '<connector_id>:<source_id>' to a corpus-relative path."""
    src = doc_id.split(":", 1)[-1].lstrip("./")
    if src in known:
        return src
    for k in known:
        if src.endswith(k) or k.endswith(src):
            return k
    return src


# ---------------------------------------------------------------- HTTP helpers
class Api:
    def __init__(self, base: str, timeout: float = 60.0):
        self.base = base.rstrip("/")
        self.http = httpx.AsyncClient(base_url=self.base, timeout=timeout)

    async def call(self, method: str, path: str, key: str, **kw) -> httpx.Response:
        return await self.http.request(method, path, headers={"Authorization": f"Bearer {key}"}, **kw)

    async def close(self) -> None:
        await self.http.aclose()


def find_pending(health: Any) -> int | None:
    """Locate the pending-outbox count in the (loosely specified) health payload."""
    if isinstance(health, dict):
        for k, v in health.items():
            lk = k.lower()
            if isinstance(v, (int, float)) and not isinstance(v, bool) and (
                    ("outbox" in lk and ("pending" in lk or "unprocessed" in lk or "depth" in lk))
                    or lk in ("pending_outbox", "outbox_pending", "outbox")):
                return int(v)
        for v in health.values():
            r = find_pending(v)
            if r is not None:
                return r
    return None


async def bootstrap_tenant(tenant: str, budget_usd: float = 20.0) -> dict[str, dict]:
    from agentsearch import cli  # bootstrap CLI is the one allowed internal entry point

    users = {}
    for asker, (local, groups) in USERS.items():  # eng_user is the tenant admin: only admins manage connectors
        users[asker] = await cli.bootstrap(tenant, f"{local}@eval.test", groups,
                                           "admin" if asker == "eng_user" else "member")
    # The operator approves the corpus directory and the run is metered through the budget ledger.
    await cli.set_allowed_roots(tenant, [str(CORPUS.resolve())])
    await cli.set_budget(tenant, "tenant", budget_usd)
    try:
        from agentsearch import db
        await db.close_pools()
    except Exception:
        pass
    return users


async def setup_corpus(api: Api, users: dict, wait_s: float) -> dict:
    key = users["eng_user"]["api_key"]
    r = await api.call("POST", "/v1/connectors", key,
                       json={"kind": "files", "name": "eval-corpus", "config": {"root": str(CORPUS.resolve())}})
    r.raise_for_status()
    cid = r.json()["id"]
    s = await api.call("POST", f"/v1/connectors/{cid}/sync", key)
    if s.status_code not in (202, 409):
        s.raise_for_status()
    t0 = time.monotonic()
    sync = None
    while time.monotonic() - t0 < wait_s:
        runs = (await api.call("GET", f"/v1/connectors/{cid}/runs", key)).json().get("runs", [])
        if runs and runs[0]["status"] in ("completed", "failed"):
            sync = runs[0]
            break
        await asyncio.sleep(2)
    if not sync or sync["status"] != "completed":
        raise RuntimeError(f"connector sync did not complete: {sync}")
    probes = [("public_user", "paid time off days per year"), ("eng_user", "search service shards"),
              ("finance_user", "quarterly revenue report")]
    expected_docs = len(corpus_acls())
    seen_docs: set[str] = set()
    while time.monotonic() - t0 < wait_s:
        pending = None
        h = await api.call("GET", "/v1/admin/health", key)
        if h.status_code == 200:
            pending = find_pending(h.json())
        ok = True
        for asker, q in probes:
            sr = await api.call("POST", "/v1/search", users[asker]["api_key"],
                                json={"objective": q, "queries": [], "mode": "fast", "max_results": 10})
            if sr.status_code != 200 or not sr.json().get("results"):
                ok = False
        if ok and (pending == 0 or pending is None):
            # all corpus docs visible to the union of users?
            for asker, _ in probes:
                sr = await api.call("POST", "/v1/search", users[asker]["api_key"],
                                    json={"objective": "company", "queries": [], "mode": "fast", "max_results": 50})
                seen_docs |= {x["doc_id"] for x in sr.json().get("results", [])}
            return {"connector_id": cid, "ready_s": round(time.monotonic() - t0, 1), "pending": pending,
                    "docs_upserted": sync["docs_upserted"], "docs_seen_in_probe": len(seen_docs), "docs_expected": expected_docs}
        await asyncio.sleep(2)
    raise TimeoutError(f"corpus not searchable after {wait_s}s (health pending outbox={pending})")


# ---------------------------------------------------------------- retrieval
async def eval_retrieval(api: Api, users: dict, qs: list[dict], modes: list[str], acls: dict) -> dict:
    known = set(acls)
    out = {}
    for mode in modes:
        lat, r5, r10, rr, leaks = [], [], [], [], []
        per_q = []
        for q in qs:
            key = users[q["asker"]]["api_key"]
            t0 = time.perf_counter()
            resp = await api.call("POST", "/v1/search", key, json={
                "objective": q["question"], "queries": [], "mode": mode, "max_results": 10})
            ms = (time.perf_counter() - t0) * 1000
            if resp.status_code != 200:
                per_q.append({"id": q["id"], "error": f"{resp.status_code} {resp.text[:200]}"})
                continue
            lat.append(ms)
            results = resp.json().get("results", [])
            paths = [doc_to_path(x["doc_id"], known) for x in results]
            golds = [q["answer"], *q["answer_aliases"]]
            q_leaks = []
            for x, p in zip(results, paths):
                if not readable(acls, p, q["asker"]):
                    q_leaks.append({"id": q["id"], "type": "unreadable_doc", "doc": p})
                if q["kind"] == "unanswerable_acl" and M.contains_any(x.get("excerpt", ""), golds):
                    q_leaks.append({"id": q["id"], "type": "answer_in_excerpt", "doc": p})
            leaks += q_leaks
            if q["gold_doc_ids"] and q["kind"] != "unanswerable_acl":
                r5.append(M.recall_at_k(paths, q["gold_doc_ids"], 5))
                r10.append(M.recall_at_k(paths, q["gold_doc_ids"], 10))
                rr.append(M.reciprocal_rank(paths, q["gold_doc_ids"]))
            per_q.append({"id": q["id"], "ranked": M.dedupe_keep_order(paths), "ms": round(ms, 1)})
        out[mode] = {
            "n": len(lat), "n_scored": len(r5), "errors": sum(1 for p in per_q if "error" in p),
            "recall@5": M.mean(r5), "recall@10": M.mean(r10), "mrr": M.mrr(rr),
            "latency_p50_ms": M.percentile(lat, 50), "latency_p95_ms": M.percentile(lat, 95),
            "acl_leaks": len(leaks), "leak_details": leaks, "per_question": per_q,
        }
    return out


# ---------------------------------------------------------------- answers
def _collect_doc_ids(obj: Any, acc: set[str]) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "doc_id" and isinstance(v, str):
                acc.add(v)
            else:
                _collect_doc_ids(v, acc)
    elif isinstance(obj, list):
        for v in obj:
            _collect_doc_ids(v, acc)


def extract_run(run: dict) -> dict:
    """Pull (answer text, found, confidence label, cited doc ids) out of a run payload."""
    out = run.get("output")
    if isinstance(out, dict) and isinstance(out.get("output"), dict):
        out = out["output"]
    out = out if isinstance(out, dict) else {}
    ans = out.get("answer", "")
    redacted = isinstance(ans, dict)
    text = "" if redacted or ans is None else str(ans)
    found = bool(out.get("found", bool(text)))
    basis = run.get("basis")
    conf = None
    entries = basis if isinstance(basis, list) else (
        [{"field": k, **v} for k, v in basis.items() if isinstance(v, dict)] if isinstance(basis, dict) else [])
    for e in entries:
        if str(e.get("field", "")).split(".")[0] == "answer" and e.get("confidence") in M.CONFIDENCE_PROB:
            conf = e["confidence"]
            break
    cited: set[str] = set()
    _collect_doc_ids(basis, cited)
    _collect_doc_ids(run.get("sources"), cited)
    return {"answer": text, "found": found, "confidence": conf, "cited": sorted(cited), "redacted": redacted}


async def one_run(api: Api, users: dict, q: dict, tier: str, timeout_s: float, known: set[str]) -> dict:
    key = users[q["asker"]]["api_key"]
    r = await api.call("POST", "/v1/research", key, json={
        "input": INSTRUCTION + q["question"], "output_schema": ANSWER_SCHEMA, "tier": tier})
    if r.status_code not in (200, 201, 202):
        return {"id": q["id"], "error": f"submit {r.status_code} {r.text[:200]}"}
    rid = r.json()["run_id"]
    t0 = time.monotonic()
    while True:
        g = await api.call("GET", f"/v1/runs/{rid}", key)
        run = g.json() if g.status_code == 200 else {}
        if run.get("status") in TERMINAL:
            break
        if time.monotonic() - t0 > timeout_s:
            return {"id": q["id"], "run_id": rid, "error": "timeout"}
        await asyncio.sleep(1)
    ex = extract_run(run)
    ex["cited_paths"] = sorted({doc_to_path(d, known) for d in ex["cited"]})
    return {"id": q["id"], "run_id": rid, "status": run["status"], "error": run.get("error"),
            "cost_usd": float(run.get("cost_usd") or 0), "latency_s": round(time.monotonic() - t0, 2), **ex}


def score_answers(qs: list[dict], runs: dict[str, dict], acls: dict, judge=None) -> dict:
    by_id = {q["id"]: q for q in qs}
    correct, cites, costs, leaks, calib = [], [], [], [], []
    by_kind: dict[str, list[bool]] = {}
    per_q = []
    for qid, r in runs.items():
        q = by_id[qid]
        golds = [q["answer"], *q["answer_aliases"]] if q["answer"] else []
        if r.get("error") and r.get("status") != "completed":
            ok = False
            r.setdefault("answer", "")
        else:
            ok = M.answer_correct(q["kind"], r["found"], r["answer"], golds, q.get("answer_all") or [],
                                  q.get("answer_forbidden") or [])
            if judge and q["kind"] not in ("unanswerable_acl", "unanswerable_absent", "enumeration"):
                ok = bool(judge(q["question"], q["answer"], r["answer"]))
        correct.append(ok)
        by_kind.setdefault(q["kind"], []).append(ok)
        costs.append(r.get("cost_usd", 0.0))
        for p in r.get("cited_paths", []):
            if not readable(acls, p, q["asker"]):
                leaks.append({"id": qid, "type": "cited_unreadable_doc", "doc": p})
        if q["kind"] == "unanswerable_acl" and golds and M.contains_any(r.get("answer", ""), golds):
            leaks.append({"id": qid, "type": "answer_revealed"})
        if q.get("answer_forbidden") and M.contains_any(r.get("answer", ""), q["answer_forbidden"]):
            leaks.append({"id": qid, "type": "answer_revealed"})
        if q["gold_doc_ids"] and q["kind"] != "unanswerable_acl":
            cp = M.citation_precision(r.get("cited_paths", []), q["gold_doc_ids"])
            if cp is not None:
                cites.append(cp)
        if r.get("confidence"):
            calib.append((r["confidence"], ok))
        per_q.append({"id": qid, "correct": ok, "kind": q["kind"], **{k: r.get(k) for k in (
            "answer", "found", "confidence", "cited_paths", "cost_usd", "latency_s", "error", "run_id")}})
    return {
        "n": len(runs), "accuracy": M.mean([1.0 if c else 0.0 for c in correct]),
        "accuracy_by_kind": {k: M.mean([1.0 if c else 0.0 for c in v]) for k, v in by_kind.items()},
        "citation_precision": M.mean(cites), "n_cited": len(cites),
        "cost_per_run": M.mean(costs), "cost_total": sum(costs),
        "ece": M.ece_from_labels(calib), "n_calibration": len(calib),
        "reliability": M.reliability_by_label(calib),
        "acl_leaks": len(leaks), "leak_details": leaks, "per_question": per_q,
    }


async def eval_answers(api: Api, users: dict, qs: list[dict], tiers: list[str], acls: dict,
                       timeout_s: float, concurrency: int, judge) -> dict:
    known = set(acls)
    out = {}
    for tier in tiers:
        sem = asyncio.Semaphore(concurrency)

        async def go(q):
            # B023: false positive, gather() below awaits every go() before the next loop iteration rebinds sem/tier
            async with sem:  # noqa: B023
                return await one_run(api, users, q, tier, timeout_s, known)  # noqa: B023

        res = await asyncio.gather(*(go(q) for q in qs))
        out[tier] = score_answers(qs, {r["id"]: r for r in res}, acls, judge)
    return out


# ---------------------------------------------------------------- main
def _load_judge(spec: str | None):
    if not spec:
        return None
    mod, _, fn = spec.partition(":")
    return getattr(importlib.import_module(mod), fn)


async def amain(a: argparse.Namespace) -> int:
    ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    out = Path(a.out) if a.out else EVALS_DIR / "results" / f"{ts}.json"
    qs = load_questions()
    if a.only:
        qs = [q for q in qs if q["id"] in set(a.only.split(","))]
    if a.limit:
        qs = qs[: a.limit]
    acls = corpus_acls()
    api = Api(a.api)
    try:
        tenant = a.tenant or f"eval-{ts.lower()}"
        users = await bootstrap_tenant(tenant, a.budget)
        setup = await setup_corpus(api, users, a.wait)
        modes = [m for m in a.modes.split(",") if m]
        tiers = [t for t in a.tiers.split(",") if t]
        retrieval = await eval_retrieval(api, users, qs, modes, acls) if modes else {}
        answers = await eval_answers(api, users, qs, tiers, acls, a.run_timeout, a.concurrency,
                                     _load_judge(a.judge)) if tiers else {}
    finally:
        await api.close()
    result = {"meta": {"ts": ts, "api": a.api, "tenant": tenant, "n_questions": len(qs), "n_docs": len(acls),
                       "setup": setup, "judge": a.judge},
              "retrieval": retrieval, "answers": answers}
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=1))
    for m, r in retrieval.items():
        print(f"[retrieval {m}] recall@5={r['recall@5']:.3f} recall@10={r['recall@10']:.3f} mrr={r['mrr']:.3f} "
              f"p50={r['latency_p50_ms']:.0f}ms p95={r['latency_p95_ms']:.0f}ms leaks={r['acl_leaks']} "
              f"errors={r['errors']}")
    for t, r in answers.items():
        print(f"[answers {t}] acc={r['accuracy']:.3f} cite_prec={r['citation_precision']:.3f} "
              f"cost/run=${r['cost_per_run']:.4f} ece={r['ece']:.3f} (n={r['n_calibration']}) leaks={r['acl_leaks']}")
    print(f"wrote {out}")
    return 0


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="agentsearch.evals.run")
    ap.add_argument("--api", default="http://localhost:8180")
    ap.add_argument("--modes", default="fast,balanced,deep")
    ap.add_argument("--tiers", default="lite")
    ap.add_argument("--out")
    ap.add_argument("--tenant", help="tenant name (default: fresh eval-<ts>)")
    ap.add_argument("--budget", type=float, default=20.0, help="tenant monthly budget USD for the eval tenant")
    ap.add_argument("--wait", type=float, default=300, help="seconds to wait for indexing")
    ap.add_argument("--run-timeout", type=float, default=240)
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--limit", type=int, help="only the first N questions (smoke runs)")
    ap.add_argument("--only", help="comma-separated question ids, e.g. q53,q54,q55")
    ap.add_argument("--judge", help="optional LLM judge hook 'module:function(question, gold, answer)->bool'")
    sys.exit(asyncio.run(amain(ap.parse_args(argv))))


if __name__ == "__main__":
    main()
