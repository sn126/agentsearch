"""CI gate.

    python -m agentsearch.evals.gate --results evals/results/<ts>.json --baseline evals/baseline.json

Fails on: any ACL leak, a recall drop > 0.03, a cost rise > 15% (vs the baseline).
A missing baseline is "record mode": the baseline is written from the results and the gate passes
(unless there are ACL leaks, which always fail and never get recorded).
Always writes evals/calibration.json: {tier: {"calibrated": ece < 0.1 and n >= 30, "ece", "n"}}.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[4]
RECALL_TOL = 0.03
COST_TOL = 0.15
ECE_MAX = 0.1
MIN_N = 30


def calibration(results: dict) -> dict:
    out = {}
    for tier, a in results.get("answers", {}).items():
        n, e = int(a.get("n_calibration", 0)), float(a.get("ece", 1.0))
        out[tier] = {"calibrated": bool(e < ECE_MAX and n >= MIN_N), "ece": e, "n": n}
    return out


def baseline_from(results: dict) -> dict:
    return {
        "retrieval": {m: {k: r[k] for k in ("recall@5", "recall@10", "mrr")}
                      for m, r in results.get("retrieval", {}).items()},
        "answers": {t: {k: a[k] for k in ("accuracy", "citation_precision", "cost_per_run")}
                    for t, a in results.get("answers", {}).items()},
        "recorded_at": results.get("meta", {}).get("ts"),
    }


def check(results: dict, baseline: dict | None) -> list[str]:
    """Return failure messages (empty = pass)."""
    fails = []
    for m, r in results.get("retrieval", {}).items():
        if r.get("acl_leaks", 0) > 0:
            fails.append(f"ACL leak: retrieval mode {m} leaked {r['acl_leaks']} time(s)")
    for t, a in results.get("answers", {}).items():
        if a.get("acl_leaks", 0) > 0:
            fails.append(f"ACL leak: tier {t} leaked {a['acl_leaks']} time(s)")
    if baseline is None:
        return fails
    for m, r in results.get("retrieval", {}).items():
        b = baseline.get("retrieval", {}).get(m)
        if not b:
            continue
        for k in ("recall@5", "recall@10"):
            if b[k] - r[k] > RECALL_TOL:
                fails.append(f"recall regression: mode {m} {k} {b[k]:.3f} -> {r[k]:.3f} (> {RECALL_TOL} drop)")
    for t, a in results.get("answers", {}).items():
        b = baseline.get("answers", {}).get(t)
        if b and b.get("cost_per_run", 0) > 0 and a["cost_per_run"] > b["cost_per_run"] * (1 + COST_TOL):
            fails.append(f"cost regression: tier {t} ${b['cost_per_run']:.4f} -> ${a['cost_per_run']:.4f} "
                         f"(> {int(COST_TOL * 100)}% rise)")
    return fails


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="agentsearch.evals.gate")
    ap.add_argument("--results", required=True)
    ap.add_argument("--baseline", default=str(REPO / "evals" / "baseline.json"))
    ap.add_argument("--calibration-out", default=str(REPO / "evals" / "calibration.json"))
    ap.add_argument("--record", action="store_true", help="overwrite the baseline from these results")
    a = ap.parse_args(argv)
    results = json.loads(Path(a.results).read_text())
    bp = Path(a.baseline)
    baseline = None if a.record or not bp.exists() else json.loads(bp.read_text())
    fails = check(results, baseline)
    Path(a.calibration_out).write_text(json.dumps(calibration(results), indent=1) + "\n")
    if fails:
        print("GATE FAILED")
        [print(" -", f) for f in fails]
        sys.exit(1)
    if baseline is None:
        bp.write_text(json.dumps(baseline_from(results), indent=1) + "\n")
        print(f"GATE PASSED (record mode: baseline written to {bp})")
    else:
        print("GATE PASSED")


if __name__ == "__main__":
    main()
