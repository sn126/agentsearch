"""Search latency benchmark. Drives the public HTTP API like the eval harness.

    python -m agentsearch.evals.bench --api http://localhost:8180 [--tenant eval-...] \
        [--modes fast,balanced,deep] [--n 12] [--parallel 3] [--extract 6] [--out bench.json]

Without --tenant it bootstraps a fresh tenant and syncs the eval corpus (as evals.run does); with --tenant
it reuses an existing eval tenant (bootstrap is idempotent and mints fresh keys).

Per mode it reports:
  - sequential: p50/p95/max wall latency of single searches, plus mean server stage timings;
  - parallel: wall time of --parallel searches fired at once (an agent step issuing several tool calls),
    the pattern that used to pile up on the CPU reranker;
  - fallbacks: searches where reranking ran out of its time budget and kept retrieval order.
--extract N times N concurrent /v1/extract calls with an objective (the extract tool's pattern).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import time
from datetime import UTC, datetime
from pathlib import Path

from agentsearch.evals import run as R


def _pct(xs: list[float], q: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, max(0, round(q * (len(xs) - 1))))]


async def _search(api: R.Api, key: str, q: str, mode: str) -> tuple[float, dict]:
    t0 = time.perf_counter()
    r = await api.call("POST", "/v1/search", key, json={"objective": q, "queries": [], "mode": mode,
                                                         "max_results": 10})
    ms = (time.perf_counter() - t0) * 1000
    r.raise_for_status()
    return ms, r.json()


async def bench_mode(api: R.Api, users: dict, qs: list[dict], mode: str, parallel: int) -> dict:
    lat: list[float] = []
    stages: dict[str, list[float]] = {}
    fallbacks = 0
    for q in qs:
        ms, body = await _search(api, users[q["asker"]]["api_key"], q["question"], mode)
        lat.append(ms)
        for k, v in body.get("timings_ms", {}).items():
            stages.setdefault(k, []).append(v)
        fallbacks += int(body.get("stats", {}).get("rerank_fallback", 0) > 0)
    out = {"n": len(lat), "p50_ms": round(statistics.median(lat)), "p95_ms": round(_pct(lat, 0.95)),
           "max_ms": round(max(lat)), "stage_mean_ms": {k: round(statistics.mean(v)) for k, v in stages.items()},
           "fallbacks": fallbacks}
    if parallel > 1:
        walls = []
        for i in range(0, len(qs) - parallel + 1, parallel):
            group = qs[i : i + parallel]
            t0 = time.perf_counter()
            res = await asyncio.gather(*(_search(api, users[q["asker"]]["api_key"], q["question"], mode)
                                         for q in group))
            walls.append((time.perf_counter() - t0) * 1000)
            out.setdefault("parallel_fallbacks", 0)
            out["parallel_fallbacks"] += sum(int(b.get("stats", {}).get("rerank_fallback", 0) > 0) for _, b in res)
        out["parallel"] = parallel
        out["parallel_wall_p50_ms"] = round(statistics.median(walls))
        out["parallel_wall_max_ms"] = round(max(walls))
    return out


async def bench_extract(api: R.Api, users: dict, qs: list[dict], n: int) -> dict:
    key = users["eng_user"]["api_key"]
    _, body = await _search(api, key, "company policies and reports", "fast")
    ids = [x["doc_id"] for x in body["results"]][:n]
    if not ids:
        return {"error": "no documents"}
    t0 = time.perf_counter()
    lat = []

    async def one(d: str, q: str) -> None:
        s = time.perf_counter()
        r = await api.call("POST", "/v1/extract", key, json={"doc_ids": [d], "objective": q})
        r.raise_for_status()
        lat.append((time.perf_counter() - s) * 1000)

    await asyncio.gather(*(one(d, qs[i % len(qs)]["question"]) for i, d in enumerate(ids)))
    return {"concurrent": len(ids), "wall_ms": round((time.perf_counter() - t0) * 1000),
            "max_ms": round(max(lat)), "p50_ms": round(statistics.median(lat))}


async def amain(a: argparse.Namespace) -> int:
    api = R.Api(a.api, timeout=a.timeout)
    try:
        if a.tenant:
            users = await R.bootstrap_tenant(a.tenant)
        else:
            a.tenant = f"bench-{datetime.now(UTC).strftime('%Y%m%dt%H%M%S')}"
            users = await R.bootstrap_tenant(a.tenant)
            await R.setup_corpus(api, users, a.wait)
        qs = R.load_questions()[: a.n]
        for q in qs[:2]:  # warm-up (model load, connection pools)
            await _search(api, users[q["asker"]]["api_key"], q["question"], "balanced")
        result: dict = {"meta": {"api": a.api, "tenant": a.tenant, "n": len(qs),
                                 "ts": datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ"), "label": a.label},
                        "modes": {}}
        for mode in [m for m in a.modes.split(",") if m]:
            result["modes"][mode] = await bench_mode(api, users, qs, mode, a.parallel)
            print(mode, json.dumps(result["modes"][mode]), flush=True)
        if a.extract:
            result["extract"] = await bench_extract(api, users, qs, a.extract)
            print("extract", json.dumps(result["extract"]), flush=True)
    finally:
        await api.close()
    if a.out:
        Path(a.out).write_text(json.dumps(result, indent=1))
    return 0


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="agentsearch.evals.bench")
    ap.add_argument("--api", default="http://localhost:8180")
    ap.add_argument("--tenant", help="existing eval tenant to reuse (default: bootstrap + sync a new one)")
    ap.add_argument("--modes", default="fast,balanced,deep")
    ap.add_argument("--n", type=int, default=12, help="questions per mode (from evals/questions.jsonl)")
    ap.add_argument("--parallel", type=int, default=3, help="searches fired at once in the parallel phase")
    ap.add_argument("--extract", type=int, default=6, help="concurrent extract calls (0 = skip)")
    ap.add_argument("--timeout", type=float, default=180)
    ap.add_argument("--wait", type=float, default=300)
    ap.add_argument("--label", default="")
    ap.add_argument("--out")
    raise SystemExit(asyncio.run(amain(ap.parse_args(argv))))


if __name__ == "__main__":
    main()
