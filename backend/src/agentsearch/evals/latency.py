"""Chat latency as the user sees it: time to first source, time to first answer token, time to the final event,
and autocomplete (`/v1/suggest`) latency. Drives the public HTTP API exactly as the web client does:

    POST /v1/chat/sessions -> POST /v1/chat/sessions/{id}/messages -> GET /v1/runs/{run_id}/events (SSE)

    python -m agentsearch.evals.latency chat --api https://search.example.com --keys keys.json [--user maria] \
        [--tier lite] [--mode auto] [--n 20] [--out chat.json]
    python -m agentsearch.evals.latency suggest --api ... --keys keys.json [--rounds 3]
    python -m agentsearch.evals.latency search --api ... --keys keys.json [--modes fast,balanced]

`--keys` is a JSON file {user: {api_key, ...}} (what evals.company's bootstrap returns); keys are never printed.
Questions default to the synthetic company drive's eval questions (evals/company/questions.jsonl): 14 semantic ones
and 6 enumeration/multihop ones, so both the fast path and the escalated research path are measured.

Times are client-side wall clock from just before the message POST: ttfs (first `source` event), ttft (first
non-empty answer `delta`), total (terminal event). Each run's server-side figures (`GET /v1/runs/{id}?debug=1`,
admins only) are added when the key may read them. Reports p50/p95 per path (quick / research).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import time
from pathlib import Path
from typing import Any

import httpx

from agentsearch.config import REPO_ROOT

QUESTIONS = REPO_ROOT / "evals" / "company" / "questions.jsonl"
DEFAULT_IDS = ["a01", "a02", "a03", "a04", "a05", "a06", "a07", "a08", "a09", "a10", "a11", "a12", "a14", "a15",
               "b02", "b03", "b09", "c02", "c05", "c08"]
SUGGEST_PREFIXES = ["br", "brack", "bracken", "inv", "invoice", "pay", "payment ter", "sec", "security pol", "ott",
                    "pilot", "msa", "series", "vend", "hollow", "data ret", "purchase", "board", "travel", "nda"]


def pct(xs: list[float], q: float) -> float | None:
    if not xs:
        return None
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, max(0, round(q * (len(xs) - 1))))], 1)


def summarize(xs: list[float]) -> dict[str, Any]:
    xs = [x for x in xs if x is not None]
    return {"n": len(xs), "p50": pct(xs, 0.5), "p95": pct(xs, 0.95),
            "mean": round(statistics.mean(xs), 1) if xs else None}


class Client:
    def __init__(self, base: str, key: str, timeout: float = 120.0):
        self.http = httpx.AsyncClient(base_url=base.rstrip("/"), timeout=timeout,
                                      headers={"Authorization": f"Bearer {key}"})

    async def close(self) -> None:
        await self.http.aclose()


async def one_chat(c: Client, question: str, tier: str, mode: str | None, timeout_s: float) -> dict[str, Any]:
    body: dict[str, Any] = {"message": question, "tier": tier}
    if mode:
        body["mode"] = mode
    # the one-shot endpoint creates the session in the same round trip; older servers: session first (untimed)
    t0 = time.perf_counter()
    r = await c.http.post("/v1/chat/messages", json=body)
    if r.status_code in (404, 405):
        s = await c.http.post("/v1/chat/sessions", json={})
        s.raise_for_status()
        t0 = time.perf_counter()
        r = await c.http.post(f"/v1/chat/sessions/{s.json()['id']}/messages", json=body)
    post_ms = (time.perf_counter() - t0) * 1000
    if r.status_code != 202:
        return {"error": f"POST messages {r.status_code}: {r.text[:200]}"}
    acc = r.json()
    rid = acc["run_id"]
    out: dict[str, Any] = {"run_id": rid, "post_ms": round(post_ms, 1), "path": acc.get("path"),
                           "reason": acc.get("reason"), "ttfs_ms": None, "ttft_ms": None, "total_ms": None,
                           "n_sources_first": 0}
    if acc.get("sources"):  # instant sources come back in the POST response: the user sees them now
        out["ttfs_ms"] = round(post_ms, 1)
        out["n_sources_post"] = len(acc["sources"])
    n_sources = 0
    event = None
    try:
        async with c.http.stream("GET", f"/v1/runs/{rid}/events", timeout=timeout_s) as resp:
            async for line in resp.aiter_lines():
                if line.startswith("event:"):
                    event = line[6:].strip()
                    continue
                if not line.startswith("data:"):
                    continue
                now = (time.perf_counter() - t0) * 1000
                try:
                    data = json.loads(line[5:].strip())
                except ValueError:
                    data = {}
                if event == "source":
                    n_sources += 1
                    if out["ttfs_ms"] is None:
                        out["ttfs_ms"] = round(now, 1)
                elif event == "state" and data.get("path") and not out.get("path"):
                    out["path"] = data["path"]
                elif event == "delta" and data.get("text") and data.get("channel", "answer") == "answer":
                    if out["ttft_ms"] is None:
                        out["ttft_ms"] = round(now, 1)
                        out["n_sources_first"] = n_sources
                elif event in ("final", "error"):
                    out["total_ms"] = round(now, 1)
                    out["status"] = data.get("status") or ("failed" if event == "error" else None)
                    out["answer"] = ((data.get("output") or {}).get("answer") or "")[:400] \
                        if isinstance(data.get("output"), dict) else None
                    out["path"] = out.get("path") or ((data.get("output") or {}).get("path")
                                                      if isinstance(data.get("output"), dict) else None)
                    if event == "error":
                        out["error"] = data.get("error")
                    break
    except httpx.HTTPError as e:
        out["error"] = f"stream: {e}"
    out["n_sources"] = n_sources
    g = await c.http.get(f"/v1/runs/{rid}", params={"debug": "1"})
    if g.status_code != 200:
        g = await c.http.get(f"/v1/runs/{rid}")
    if g.status_code == 200:
        run = g.json()
        out["cost_usd"] = run.get("cost_usd")
        tm = run.get("timing") or {}
        if tm:
            out["server"] = {k: tm.get(k) for k in ("total_ms", "ttfs_ms", "ttft_ms")}
            out["server_phases"] = tm.get("phases")
            out["models"] = sorted({x.get("model") for x in tm.get("llm_calls") or [] if x.get("model")})
    return out


async def chat_cmd(a: argparse.Namespace) -> dict[str, Any]:
    keys = json.loads(Path(a.keys).read_text())
    qs = {q["id"]: q for q in (json.loads(x) for x in QUESTIONS.read_text().splitlines() if x.strip())}
    ids = a.ids.split(",") if a.ids else DEFAULT_IDS
    ids = ids[: a.n]
    c = Client(a.api, keys[a.user]["api_key"])
    rows = []
    try:
        for qid in ids:
            q = qs[qid]
            r = await one_chat(c, q["question"], a.tier, a.mode, a.timeout)
            r.update(id=qid, shape=q["shape"])
            rows.append(r)
            print(f"{qid:4} {q['shape'][:5]:5} path={r.get('path') or '-':8} ttfs={r.get('ttfs_ms')} "
                  f"ttft={r.get('ttft_ms')} total={r.get('total_ms')} cost={r.get('cost_usd')} "
                  f"{r.get('status') or r.get('error') or ''}", flush=True)
    finally:
        await c.close()
    report: dict[str, Any] = {"api": a.api, "tier": a.tier, "mode": a.mode, "n": len(rows),
                              "cost_usd": round(sum(float(r.get("cost_usd") or 0) for r in rows), 4)}
    groups = {"all": rows}
    for p in sorted({r.get("path") or "unknown" for r in rows}):
        groups[p] = [r for r in rows if (r.get("path") or "unknown") == p]
    for name, rs in groups.items():
        report[name] = {k: summarize([r.get(f"{k}_ms") for r in rs]) for k in ("ttfs", "ttft", "total", "post")}
    report["runs"] = rows
    return report


async def suggest_cmd(a: argparse.Namespace) -> dict[str, Any]:
    keys = json.loads(Path(a.keys).read_text())
    c = Client(a.api, keys[a.user]["api_key"])
    wall: list[float] = []
    server: list[float] = []
    samples = []
    try:
        for _ in range(a.rounds):
            for q in SUGGEST_PREFIXES:
                t0 = time.perf_counter()
                r = await c.http.get("/v1/suggest", params={"q": q})
                ms = (time.perf_counter() - t0) * 1000
                r.raise_for_status()
                j = r.json()
                wall.append(ms)
                if j.get("took_ms") is not None:
                    server.append(float(j["took_ms"]))
                if len(samples) < len(SUGGEST_PREFIXES):
                    samples.append({"q": q, "top": [s.get("text") for s in j.get("suggestions", [])[:3]]})
    finally:
        await c.close()
    return {"api": a.api, "wall": summarize(wall), "server": summarize(server), "samples": samples}


async def search_cmd(a: argparse.Namespace) -> dict[str, Any]:
    keys = json.loads(Path(a.keys).read_text())
    qs = {q["id"]: q for q in (json.loads(x) for x in QUESTIONS.read_text().splitlines() if x.strip())}
    c = Client(a.api, keys[a.user]["api_key"])
    out: dict[str, Any] = {}
    try:
        for mode in a.modes.split(","):
            wall, total = [], []
            for qid in DEFAULT_IDS:
                t0 = time.perf_counter()
                r = await c.http.post("/v1/search", json={"objective": qs[qid]["question"], "mode": mode,
                                                          "max_results": 8})
                wall.append((time.perf_counter() - t0) * 1000)
                r.raise_for_status()
                total.append(r.json().get("timings_ms", {}).get("total"))
            out[mode] = {"wall": summarize(wall), "server": summarize(total)}
    finally:
        await c.close()
    return out


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="agentsearch.evals.latency")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("chat", "suggest", "search"):
        p = sub.add_parser(name)
        p.add_argument("--api", required=True)
        p.add_argument("--keys", required=True, help="JSON {user: {api_key}}; keys are never printed")
        p.add_argument("--user", default="maria")
        p.add_argument("--out")
        if name == "chat":
            p.add_argument("--tier", default="lite")
            p.add_argument("--mode", default=None, help="auto | quick | research (omit for the server default)")
            p.add_argument("--n", type=int, default=20)
            p.add_argument("--ids", help="comma-separated company question ids")
            p.add_argument("--timeout", type=float, default=240)
        if name == "suggest":
            p.add_argument("--rounds", type=int, default=3)
        if name == "search":
            p.add_argument("--modes", default="fast,balanced")
    a = ap.parse_args(argv)
    fn = {"chat": chat_cmd, "suggest": suggest_cmd, "search": search_cmd}[a.cmd]
    res = asyncio.run(fn(a))
    text = json.dumps(res, indent=1, default=str)
    if a.out:
        Path(a.out).write_text(text + "\n")
    summary = {k: v for k, v in res.items() if k != "runs"} if isinstance(res, dict) else res
    print(json.dumps(summary, indent=1, default=str))


if __name__ == "__main__":
    main()
