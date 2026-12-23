"""Fact-layer eval: field precision/recall per (tier x document type), classification, and
enumeration F1 of query_documents over the extracted facts, against evals/company (facts_gold.json, generated from
the same data model as the corpus by `evals/company/generate.py --facts-only`).

Runs the product's own pipeline (facts/pipeline.py) in-process over the 101 synthetic documents (text as the
product's extractor produced it, from ground_truth.json); no database, no API. The enumeration part feeds the
extracted facts to the same aggregation code query_documents uses (facts/query.run) with the structured requests
a planner would issue for b01-b12 (and seven multihop questions joined in code), as the broadest user (maria).

    uv run python -m agentsearch.evals.facts run --llm none                 # T0 rules
    uv run python -m agentsearch.evals.facts run --llm none --gliner        # T0 rules + GLiNER (needs `gliner`)
    AS_LLM_PROVIDER=fake uv run python -m agentsearch.evals.facts run --llm fake
    AS_MODEL_PRESET=t2 AS_OPENAI_COMPAT_BASE_URL=http://localhost:11434/v1 AS_OPENAI_COMPAT_MODEL=qwen3.8:27b \\
        uv run python -m agentsearch.evals.facts run --llm routed           # T2, free (local Ollama)
    AS_MODEL_PRESET=t1 uv run python -m agentsearch.evals.facts run --llm routed --stage-tier lite   # T1 (paid)
    uv run python -m agentsearch.evals.facts matrix results/*.json          # markdown matrix + gate

Gate: precision >= 0.95 at every tier and type; enumeration F1 >= 0.95 at T1 and
>= 0.90 at T2.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from collections import defaultdict
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from agentsearch.facts import normalize as N
from agentsearch.facts import query as Q
from agentsearch.facts import resolve
from agentsearch.facts.pipeline import DocInput, process
from agentsearch.facts.store import to_rows

REPO = Path(__file__).resolve().parents[4]
HOME = REPO / "evals" / "company"
OUT = HOME / "results" / "facts"
GATE_PRECISION = 0.95
GATE_F1 = {"T1": 0.95, "T2": 0.90}
ASKER = "maria"


def load() -> tuple[dict, dict, list[dict]]:
    truth = json.loads((HOME / "ground_truth.json").read_text())
    gold = json.loads((HOME / "facts_gold.json").read_text())
    qs = [json.loads(x) for x in (HOME / "questions.jsonl").read_text().splitlines() if x.strip()]
    return truth, gold, qs


# ---------------------------------------------------------------- extraction run

async def extract_all(truth: dict, llm=None, gliner=None, concurrency: int = 4,
                      self_names: list[str] | None = None) -> dict[str, dict]:
    sem = asyncio.Semaphore(concurrency)
    out: dict[str, dict] = {}

    async def one(d: dict) -> None:
        async with sem:
            t0 = time.monotonic()
            r = await process(DocInput(d["path"], 1, d["title"], d["text"], d["path"]), llm=llm, gliner=gliner,
                              self_names=self_names)
            out[d["path"]] = {"doc_type": r.doc_type, "type_confidence": r.type_confidence,
                              "classifier": r.classifier, "status": r.status, "extractor": r.extractor,
                              "error": r.error, "stats": r.stats, "seconds": round(time.monotonic() - t0, 2),
                              "rows": [{k: (v.isoformat() if hasattr(v, "isoformat") else
                                            str(v) if isinstance(v, Decimal) else v) for k, v in row.items()}
                                       for row in to_rows(r.facts)]}
            print(f"  {d['path'][:70]:70s} {r.doc_type:20s} {r.status:12s} {len(r.facts):3d} facts "
                  f"{time.monotonic() - t0:5.1f}s", flush=True)

    await asyncio.gather(*(one(d) for d in truth["docs"]))
    return out


def _rows_for(extracted: dict[str, dict], doc_type: str, paths: set[str] | None = None) -> list[dict]:
    """Extraction output -> fact rows as query.load returns them (current version, status ok, given type)."""
    rows = []
    for p, e in sorted(extracted.items()):
        if e["doc_type"] != doc_type or e["status"] != "ok" or (paths is not None and p not in paths):
            continue
        base = {"doc_id": p, "doc_version": 1, "title": p.rsplit("/", 1)[-1], "uri": None}
        if not e["rows"]:
            rows.append({**base, "field": None})
        for r in e["rows"]:
            rr = dict(r)
            if rr.get("value_num") is not None:
                rr["value_num"] = Decimal(str(rr["value_num"]))
            if rr.get("value_date"):
                rr["value_date"] = N.to_date(rr["value_date"])
            rows.append({**base, **rr})
    return rows


# ---------------------------------------------------------------- field scoring

class Mapper:
    """Predicted names -> gold keys (entity keys, person:<k>, 'self')."""

    def __init__(self, gold: dict):
        self.ent = gold["entities"]
        self.people = gold["people"]
        self.self_names = gold["self_names"]

    def org(self, name: str) -> str:
        if any(resolve.rule_match(name, s) for s in self.self_names):
            return "self"
        n = N.name_norm(name)
        for k, aliases in self.ent.items():
            if k.startswith(("person:", "INV-", "PO-")):
                continue
            if any(N.name_norm(a) == n for a in aliases):
                return k
        for k, aliases in self.ent.items():
            if not k.startswith(("person:", "INV-", "PO-")) and any(resolve.rule_match(name, a) for a in aliases):
                return k
        return f"?{name}"

    def person(self, name: str) -> str:
        toks = N.person_tokens(name)
        for k, aliases in self.people.items():
            full = N.person_tokens(max(aliases, key=len))
            if toks and all(t in full for t in toks):
                return k
        return f"?{name}"


def _pred_values(extracted: dict[str, dict], domains: list[str]) -> dict[str, dict[str, list]]:
    """path -> field -> predicted values (verified only), incl. virtual fields, via the production code path."""
    out: dict[str, dict[str, list]] = {}
    for t in ("invoice", "purchase_order", "contract", "security_assessment", "policy", "ticket"):
        rows = _rows_for(extracted, t)
        docs, *_ = Q.build_docs(rows, None, domains, include_unverified=False)
        for d in docs:
            out[d.doc_id] = {f: vs for f, vs in d.values.items() if f != "__unverified__"}
    return out


def _norm_pred(kind: str, v: Q.Val, m: Mapper) -> Any:
    if kind == "party":
        return m.org(v.raw or str(v.value))
    if kind == "person":
        return m.person(str(v.value))
    if kind == "money":
        return [float(v.value[0]), v.value[1]] if isinstance(v.value, tuple) else None
    if kind == "date":
        return v.value.isoformat() if hasattr(v.value, "isoformat") else str(v.value)
    if kind == "int":
        return int(v.value)
    if kind == "id":
        return N.id_key(str(v.value))
    return str(v.value).lower()


def _norm_gold(kind: str, g: Any) -> Any:
    if g is None:
        return None
    if kind == "money":
        return [float(g[0]), g[1]]
    if kind == "id":
        return N.id_key(g)
    if kind in ("enum",):
        return str(g).lower()
    return g


KIND_OF = {"counterparties": "party", "our_signer": "person", "signed_date": "date"}
PRED_FIELD = {"counterparties": "counterparty"}


def score_fields(gold: dict, extracted: dict[str, dict], domains: list[str]) -> dict[str, Any]:
    from agentsearch.facts.schemas import SCHEMAS

    m = Mapper(gold)
    pred = _pred_values(extracted, domains)
    cells: dict[str, dict[str, int]] = defaultdict(lambda: {"tp": 0, "fp": 0, "fn": 0})
    by_field: dict[str, dict[str, int]] = defaultdict(lambda: {"tp": 0, "fp": 0, "fn": 0})
    errors: list[dict] = []
    cls = defaultdict(lambda: {"tp": 0, "fp": 0, "fn": 0})
    for path, g in gold["docs"].items():
        e = extracted.get(path) or {}
        gt, pt = g["doc_type"], e.get("doc_type", "other") if e.get("status") != "unclassified" else "other"
        if gt == pt:
            cls[gt]["tp"] += 1
        else:
            cls[gt]["fn"] += 1
            cls[pt]["fp"] += 1
        if gt == "other" and pt == "other":
            continue
        pv = pred.get(path, {})
        if pt != gt and pt != "other":  # wrong type: every value it produced is a false positive
            n = sum(len(v) for v in pv.values())
            cells[pt]["fp"] += n
            errors.append({"doc": path, "error": f"classified {pt}, gold {gt}", "values": n})
        if gt == "other":
            continue
        schema = SCHEMAS[gt]
        for fname, gval in g["fields"].items():
            kind = KIND_OF.get(fname) or (schema.field(fname).kind if schema.field(fname) else "text")
            pvals = [] if pt != gt else pv.get(PRED_FIELD.get(fname, fname), [])
            if fname == "counterparties":
                want = set(gval or [])
                got = {_norm_pred("party", v, m) for v in pvals} - {"self"}
                tp, fp, fn = len(want & got), len(got - want), len(want - got)
            else:
                gv = _norm_gold(kind, gval)
                got_l = [_norm_pred(kind, v, m) for v in pvals]
                got = got_l[0] if got_l else None
                if fname in ("our_signer", "signed_date") and len(set(map(str, got_l))) > 1:
                    got = "|".join(sorted(map(str, got_l)))
                tp = int(got is not None and gv is not None and got == gv)
                fp = int(got is not None and got != gv)
                fn = int(gv is not None and got != gv)
            for c in (cells[gt], by_field[f"{gt}.{fname}"]):
                c["tp"] += tp
                c["fp"] += fp
                c["fn"] += fn
            if fp or fn:
                errors.append({"doc": path, "field": fname, "gold": gval,
                               "pred": [_norm_pred(kind, v, m) for v in pvals] if pvals else None})

    def prf(c: dict[str, int]) -> dict[str, Any]:
        p = c["tp"] / (c["tp"] + c["fp"]) if c["tp"] + c["fp"] else None
        r = c["tp"] / (c["tp"] + c["fn"]) if c["tp"] + c["fn"] else None
        f = 2 * p * r / (p + r) if p and r else (0.0 if p is not None and r is not None else None)
        return {**c, "precision": _r(p), "recall": _r(r), "f1": _r(f)}

    tot = {"tp": 0, "fp": 0, "fn": 0}
    for c in cells.values():
        for k in tot:
            tot[k] += c[k]
    return {"by_type": {t: prf(c) for t, c in sorted(cells.items())}, "overall": prf(tot),
            "by_field": {f: prf(c) for f, c in sorted(by_field.items())},
            "classification": {t: prf(c) for t, c in sorted(cls.items())}, "errors": errors}


def _r(x: float | None) -> float | None:
    return None if x is None else round(x, 4)


# ---------------------------------------------------------------- enumeration via query_documents

def _q(doc_type: str, filters: list[tuple] = (), **kw) -> Q.QueryInput:
    return Q.QueryInput(doc_type=doc_type, filters=[Q.Filter(field=f, op=o, value=v) for f, o, v in filters], **kw)


def _ids(res: Q.Result, field: str) -> set[str]:
    return {str(r.values[field][0].value).upper() for r in res.records if r.values.get(field)}


def _groups(res: Q.Result) -> dict[str, dict]:
    return {g["key"]: g for g in res.groups}


def _sum(res_or_group: Any, cur: str = "USD") -> float | None:
    a = res_or_group.agg if isinstance(res_or_group, Q.Result) else res_or_group
    s = (a.get("sum") or {}).get(cur)
    return float(s) if s is not None else None


class Tracing(dict):
    """qid -> answer, remembering which query_documents calls each answer was built from (those made since the
    previous answer was set; a result reused by a later question is attributed to the first)."""

    def __init__(self, calls: list):
        super().__init__()
        self.calls, self.trace, self._seen = calls, {}, 0

    def __setitem__(self, k, v):
        self.trace[k] = self.calls[self._seen:]
        self._seen = len(self.calls)
        super().__setitem__(k, v)


def benchmark_row(q: dict, gold: dict, ans: dict, score: dict, calls: list, extracted: dict[str, dict]) -> dict:
    """One row of the enumeration benchmark: what was expected, what the query layer returned, and how it is
    backed. Each call is replayed through the tool's count gate (consistency.ledger) with every record's documents
    numbered as the tool numbers them; `verified_pct` is the share of the backing documents' extracted values
    (of the queried type) that passed verification."""
    from agentsearch.facts import consistency

    expected = gold.get("count") if gold.get("count") is not None else (
        len(gold["items"]) if gold.get("items") is not None else None)
    returned = ans.get("count") if ans.get("count") is not None else (
        len(ans["items"]) if ans.get("items") is not None else None)
    cited, backing_docs, gates = 0, set(), []
    for _q, res in calls:
        sid_of: dict[str, str] = {}
        for r in res.records:
            for d in r.docs:
                sid_of.setdefault(d.doc_id, f"S{len(sid_of) + 1}")
        lg = consistency.ledger(res, sid_of)
        gates.append(lg["ok"])
        cited += lg["cited_records"]
        backing_docs.update(sid_of)
    vals = [r for p in backing_docs for r in extracted[p]["rows"]]
    ver = sum(1 for r in vals if r["verified"])
    return {"id": q["id"], "question": q["question"], "expected": expected, "returned": returned,
            "count_exact": None if expected is None or returned is None else expected == returned,
            "expected_amount": gold.get("amount"), "returned_amount": ans.get("amount"),
            "queries": len(calls), "records_cited": cited, "documents_cited": len(backing_docs),
            "verified_pct": round(100 * ver / len(vals), 1) if vals else None,
            "count_check": all(gates) if gates else None, "f1": score.get("f1"), "correct": score["correct"]}


def benchmark_table(res: dict) -> str:
    """Markdown: the enumeration benchmark of one run (publishable; corpus evals/company, asker maria)."""
    per = res["enumeration"]["per_question"]
    lines = [f"Enumeration benchmark: {res['label']} ({res['at']}), evals/company, asker maria",
             "",
             "| Q | Question | Expected | Returned | Exact | Amount exp. / ret. | Queries | Records cited | "
             "Docs cited | Verified % | Count check | F1 |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for qid in sorted(per):
        b = per[qid]["benchmark"]
        amt = ("" if b["expected_amount"] is None else
               f"{b['expected_amount']:,.2f} / " + ("-" if b["returned_amount"] is None else
                                                    f"{float(b['returned_amount']):,.2f}"))
        exact = "yes" if per[qid]["correct"] else "NO"
        lines.append(f"| {qid} | {b['question']} | {b['expected'] if b['expected'] is not None else '-'} | "
                     f"{b['returned'] if b['returned'] is not None else '-'} | {exact} | {amt} | {b['queries']} | "
                     f"{b['records_cited']} | {b['documents_cited']} | "
                     f"{b['verified_pct'] if b['verified_pct'] is not None else '-'} | "
                     f"{'pass' if b['count_check'] else 'FAIL' if b['count_check'] is False else '-'} | "
                     f"{b['f1'] if b['f1'] is not None else '-'} |")
    e = res["enumeration"]
    lines += ["", f"Exact: enumeration {e['enumeration_correct']}/{e['enumeration_n']}, multi-hop "
                  f"{e['multihop_correct']}/{e['multihop_n']}. Expected = ground truth (generate.py); Returned = "
                  "query_documents over the asker's readable documents; Records cited = records behind the "
                  "returned counts, each carrying a source; Count check = the tool's count-equals-citations gate."]
    return "\n".join(lines)


def enumeration_answers(run, A: dict | None = None) -> dict[str, dict]:
    """Structured requests per question (what a planner would send), answered by the production aggregation.
    `run(q)` -> query.Result over the asker's visible facts. -> qid -> {items, count, amount}."""
    A = {} if A is None else A
    msa = [("contract_kind", "eq", "msa"), ("status", "eq", "signed")]
    r = run(_q("contract", [*msa, ("counterparty_role", "eq", "supplier")], group_by="counterparty"))
    A["b01"] = {"items": list(_groups(r)), "count": len(r.groups)}
    r = run(_q("invoice", [("status", "eq", "overdue")], aggregate="sum", field="amount"))
    A["b02"] = {"items": sorted(_ids(r, "invoice_number")), "count": r.total, "amount": _sum(r)}
    r = run(_q("contract", [*msa, ("counterparty_role", "eq", "customer")], group_by="counterparty"))
    A["b03"] = {"items": list(_groups(r)), "count": len(r.groups)}
    r = run(_q("invoice", [("customer", "eq", "Brackenfield Health Systems")], aggregate="sum", field="amount"))
    A["b04"] = {"amount": _sum(r)}
    r = run(_q("invoice", [("invoice_date", "eq", "2025"), ("status", "ne", "void")], aggregate="count"))
    A["b05"] = {"items": sorted(_ids(r, "invoice_number")), "count": r.total}
    r = run(_q("contract", [("contract_kind", "eq", "pilot"), ("status", "eq", "signed"),
                            ("signed_date", "eq", "2024")], group_by="counterparty"))
    A["b06"] = {"items": list(_groups(r)), "count": len(r.groups)}
    r = run(_q("contract", [("contract_kind", "eq", "pilot"), ("status", "eq", "draft")], group_by="counterparty"))
    A["b07"] = {"items": list(_groups(r)), "count": len(r.groups)}
    r = run(_q("purchase_order", [("po_date", "eq", "2025")], aggregate="sum", field="total"))
    A["b08"] = {"items": sorted(_ids(r, "po_number")), "count": r.total, "amount": _sum(r)}
    r = run(_q("security_assessment", [("risk_rating", "in", ["medium", "high", "critical"])], group_by="vendor"))
    A["b09"] = {"items": list(_groups(r)), "count": len(r.groups)}
    r = run(_q("contract", [("contract_kind", "eq", "nda"), ("status", "eq", "signed")], group_by="counterparty"))
    A["b10"] = {"items": list(_groups(r)), "count": len(r.groups)}
    r = run(_q("invoice", [("status", "eq", "sent")], aggregate="sum", field="amount"))
    A["b11"] = {"items": sorted(_ids(r, "invoice_number")), "count": r.total, "amount": _sum(r)}
    r = run(_q("invoice", [("customer", "eq", "Ivybridge Pharmacy Group"), ("status", "eq", "paid")],
               aggregate="sum", field="amount"))
    A["b12"] = {"amount": _sum(r)}

    # multihop: two structured requests joined on entity clusters (rule_match), as a planner would
    def same(a: str, bs: list[str]) -> bool:
        return any(resolve.rule_match(a, b) for b in bs)

    cust_msa = list(_groups(run(_q("contract", [*msa, ("counterparty_role", "eq", "customer")],
                                   group_by="counterparty"))))
    over = run(_q("invoice", [("status", "eq", "overdue")], group_by="customer"))
    A["c02"] = {"items": [g for g in _groups(over) if same(g, cust_msa)]}
    A["c02"]["count"] = len(A["c02"]["items"])
    vend_msa = list(_groups(run(_q("contract", [*msa, ("counterparty_role", "eq", "supplier")],
                                   group_by="counterparty"))))
    risky = run(_q("security_assessment", [("risk_rating", "in", ["medium", "high", "critical"])], group_by="vendor"))
    A["c03"] = {"items": [g for g in _groups(risky) if same(g, vend_msa)]}
    A["c03"]["count"] = len(A["c03"]["items"])
    net30 = list(_groups(run(_q("contract", [*msa, ("counterparty_role", "eq", "customer"),
                                             ("payment_terms_days", "eq", 30)], group_by="counterparty"))))
    outst = run(_q("invoice", [("status", "in", ["sent", "overdue"])], aggregate="sum", field="amount",
                   group_by="customer"))
    gs = [g for k, g in _groups(outst).items() if same(k, net30)]
    A["c04"] = {"items": [g["key"] for g in gs], "amount": sum(_sum(g) or 0 for g in gs)}
    samir = list(_groups(run(_q("contract", [("contract_kind", "in", ["pilot", "nda"]),
                                             ("our_signer", "eq", "Samir Achterberg")], group_by="counterparty"))))
    A["c06"] = {"items": [g for g in _groups(over) if same(g, samir)]}
    A["c06"]["count"] = len(A["c06"]["items"])
    r = run(_q("contract", [("status", "eq", "signed"), ("contract_kind", "in", ["nda", "pilot", "msa", "sow"]),
                            ("counterparty_role", "ne", "supplier")], group_by="our_signer"))
    top = r.groups[0] if r.groups else None
    A["c09"] = {"items": [f"person:{top['key']}"] if top else [], "count": top["count"] if top else None}
    inv26 = list(_groups(run(_q("invoice", [("invoice_date", "eq", "2026")], group_by="customer"))))
    A["c10"] = {"items": inv26, "count": len(inv26)}
    pil24 = list(_groups(run(_q("contract", [("contract_kind", "eq", "pilot"), ("status", "eq", "signed"),
                                             ("signed_date", "eq", "2024")], group_by="counterparty"))))
    over_sum = run(_q("invoice", [("status", "eq", "overdue")], aggregate="sum", field="amount", group_by="customer"))
    gs = [g for k, g in _groups(over_sum).items() if same(k, pil24) and not same(k, cust_msa)]
    A["c11"] = {"items": [g["key"] for g in gs], "count": len(gs), "amount": sum(_sum(g) or 0 for g in gs)}
    return A


def score_enumeration(gold: dict, truth: dict, qs: list[dict], extracted: dict[str, dict],
                      domains: list[str]) -> dict[str, Any]:
    readable = {d["path"] for d in truth["docs"] if set(d["acl"]) & set(truth["users"][ASKER]["principals"])
                and not set(d.get("deny") or []) & set(truth["users"][ASKER]["principals"])}
    m = Mapper(gold)
    calls: list[tuple[Q.QueryInput, Q.Result]] = []

    def run(q: Q.QueryInput) -> Q.Result:
        rows = _rows_for(extracted, q.doc_type, readable)
        res = Q.run(q, rows, {}, None, domains)
        calls.append((q, res))
        return res

    answers = enumeration_answers(run, Tracing(calls))
    by_id = {q["id"]: q for q in qs}
    per: dict[str, dict] = {}
    for qid, a in answers.items():
        g = by_id[qid]["gold"]
        res: dict[str, Any] = {"answer": a}
        if g.get("items") is not None and "items" in a:
            got = set()
            for it in a["items"]:
                s = str(it)
                if s.startswith("person:"):
                    got.add(m.person(s.split(":", 1)[1]) if not s.split(":", 1)[1].startswith("person:")
                            else s.split(":", 1)[1])
                elif N.id_key(s)[:3] in ("INV", "PO2") or s.upper().startswith(("INV", "PO-")):
                    got.add(s.upper())
                else:
                    got.add(m.org(s))
            want = {x.upper() if x.upper().startswith(("INV", "PO-")) else x for x in g["items"]}
            tp = len(got & want)
            p = tp / len(got) if got else (1.0 if not want else 0.0)
            r = tp / len(want) if want else 1.0
            res.update(items_got=sorted(got), items_want=sorted(want), precision=round(p, 4), recall=round(r, 4),
                       f1=round(2 * p * r / (p + r), 4) if p + r else 0.0)
        if g.get("count") is not None and a.get("count") is not None:
            res["count_exact"] = a["count"] == g["count"]
        if g.get("amount") is not None:
            res["amount_exact"] = a.get("amount") is not None and abs(float(a["amount"]) - float(g["amount"])) < 0.005
        parts = [res.get("f1", 1.0) == 1.0, res.get("count_exact", True), res.get("amount_exact", True)]
        res["correct"] = all(parts)
        res["benchmark"] = benchmark_row(by_id[qid], g, a, res, answers.trace.get(qid, []), extracted)
        per[qid] = res
    b = [v for k, v in per.items() if k.startswith("b")]
    c = [v for k, v in per.items() if k.startswith("c")]

    def mean(xs: list[float]) -> float | None:
        return round(sum(xs) / len(xs), 4) if xs else None

    return {"enumeration_f1": mean([v["f1"] for v in b if "f1" in v]),
            "enumeration_correct": sum(v["correct"] for v in b), "enumeration_n": len(b),
            "multihop_f1": mean([v["f1"] for v in c if "f1" in v]),
            "multihop_correct": sum(v["correct"] for v in c), "multihop_n": len(c), "per_question": per}


# ---------------------------------------------------------------- held-out wording variants

_MONTHS = ("January February March April May June July August September October November December").split()
VARIANT_RULES: list[tuple[str, str]] = [
    (r"\bInvoice date:", "Date of invoice:"), (r"\bBill to:", "Customer:"), (r"\bAmount due:", "Total due:"),
    (r"\bPayment terms: Net (\d+)( days)?", r"Terms: \1 days net"), (r"\bPO date:", "Order date:"),
    (r"\bSupplier:", "Vendor:"), (r"^Total:", "Order total:"), (r"\bApproved by:", "Authorised by:"),
    (r"\bOverall risk rating:", "Risk rating:"), (r"\bAssessment date:", "Date of assessment:"),
    (r"\bAssessor:", "Assessed by:"), (r"\bEffective date:", "Effective as of"),
    (r"^Between (.+?) and (.+?)\.+$", r"This agreement is made between \1 and \2."),
    (r"Signed for (.+?) by ([A-Z][^,\n]+), ([^,\n]+), on\s+(\S+?)\.", r"For \1: \2 (\3), signed \4."),
    (r"PAID - payment received in full", "Paid in full"), (r"\$(\d)", r"USD \1"),
]


def variant(text: str) -> str:
    """The same document in different wording: other field labels, dates as "2 November 2023", amounts as
    "USD 9,000.00", signature blocks as "For X: Name (Title), signed <date>."."""
    import re
    for pat, rep in VARIANT_RULES:
        text = re.sub(pat, rep, text, flags=re.MULTILINE)
    return re.sub(r"\b(\d{4})-(\d{2})-(\d{2})\b",
                  lambda m: f"{int(m.group(3))} {_MONTHS[int(m.group(2)) - 1]} {m.group(1)}", text)


# ---------------------------------------------------------------- CLI

class CachedProvider:
    """Replays recorded model responses by request hash (re-scoring after a rules change costs nothing); new
    requests go to the wrapped provider and are recorded. The cache file holds model output only."""

    def __init__(self, inner, path: Path):
        self.inner, self.path = inner, path
        self.data: dict[str, Any] = json.loads(path.read_text()) if path.exists() else {}
        self.hits = 0

    async def create(self, body: dict, ctx) -> dict:
        import hashlib
        k = hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()
        if k in self.data:
            self.hits += 1
            return self.data[k]
        msg = await self.inner.create(body, ctx)
        self.data[k] = msg
        self.path.write_text(json.dumps(self.data))
        return msg


async def amain(a: argparse.Namespace) -> int:
    truth, gold, qs = load()
    if a.limit:
        truth = {**truth, "docs": truth["docs"][: a.limit]}
    if a.variants:
        truth = {**truth, "docs": [{**d, "text": variant(d["text"])} for d in truth["docs"]]}
    llm = None
    tier, model = "T0", None
    if a.llm == "fake":
        from agentsearch.facts.llm import ProviderLLM
        from agentsearch.llm.providers import FakeProvider
        llm, tier, model = ProviderLLM("fake-model", FakeProvider()), "fake", "fake-model"
    elif a.llm == "routed":
        from agentsearch.facts.llm import ProviderLLM
        from agentsearch.llm.providers import get_provider
        from agentsearch.llm.routing import routing
        c = routing().choose("extract", a.stage_tier)
        spec = routing().spec(c.model)
        prov = CachedProvider(get_provider(), Path(a.cache)) if a.cache else None
        llm, model = ProviderLLM(c.model, provider=prov, tier=a.stage_tier), c.model
        tier = spec.tier if spec else "?"
    gl = None
    if a.gliner:
        from agentsearch.facts.gliner import Gliner
        gl = Gliner(a.gliner_model)
    label = a.label or (f"{tier}" + ("+gliner" if gl else "") + (f"-{model}" if model else "") +
                        ("-variants" if a.variants else ""))
    domains = [truth["domain"]]
    t0 = time.monotonic()
    extracted = await extract_all(truth, llm=llm, gliner=gl, concurrency=a.concurrency,
                                  self_names=[truth["company"]] if a.self_names else None)
    secs = round(time.monotonic() - t0, 1)
    fields = score_fields(gold, extracted, domains) if not a.limit else {}
    enum = score_enumeration(gold, truth, qs, extracted, domains) if not a.limit else {}
    usage = llm.usage.__dict__ if llm is not None else {}
    res = {"label": label, "tier": tier, "model": model, "gliner": a.gliner_model if gl else None,
           "at": datetime.now(UTC).isoformat(timespec="seconds"), "seconds": secs, "usage": usage,
           "fields": fields, "enumeration": enum, "extracted": extracted}
    OUT.mkdir(parents=True, exist_ok=True)
    out = Path(a.out) if a.out else OUT / f"{label.replace(':', '_').replace('/', '_')}.json"
    out.write_text(json.dumps(res, indent=1, default=str) + "\n")
    print(f"wrote {out}")
    if fields:
        bench = out.with_suffix(".benchmark.md")
        bench.write_text(benchmark_table(res) + "\n")
        print(f"wrote {bench}")
        print(summary_line(res))
    return 0


def summary_line(res: dict) -> str:
    f, e = res["fields"]["overall"], res["enumeration"]
    return (f"{res['label']}: precision {f['precision']} recall {f['recall']} | enumeration F1 "
            f"{e['enumeration_f1']} ({e['enumeration_correct']}/{e['enumeration_n']} exact), multihop "
            f"{e['multihop_correct']}/{e['multihop_n']} | {res['seconds']}s, "
            f"${(res.get('usage') or {}).get('cost_usd', 0):.4f}")


def matrix(paths: list[str]) -> str:
    rs = [json.loads(Path(p).read_text()) for p in paths]
    types = sorted({t for r in rs for t in r["fields"]["by_type"]})
    lines = ["| Tier | " + " | ".join(types) + " | all | classif. acc. | enum F1 (exact) | multihop exact | gate |",
             "|---" * (len(types) + 6) + "|"]
    for r in rs:
        cells = []
        for t in types:
            c = r["fields"]["by_type"].get(t)
            cells.append(f"P {c['precision']} / R {c['recall']}" if c else "-")
        o = r["fields"]["overall"]
        cl = r["fields"]["classification"]
        acc = sum(c["tp"] for c in cl.values()) / max(1, sum(c["tp"] + c["fn"] for c in cl.values()))
        e = r["enumeration"]
        ok_p = all((c["precision"] or 1.0) >= GATE_PRECISION for c in r["fields"]["by_type"].values())
        need = GATE_F1.get(r["tier"])
        ok_f = need is None or (e["enumeration_f1"] or 0) >= need
        gate = "pass" if ok_p and ok_f else "FAIL"
        lines.append(f"| {r['label']} | " + " | ".join(cells) + f" | P {o['precision']} / R {o['recall']} | "
                     f"{acc:.3f} | {e['enumeration_f1']} ({e['enumeration_correct']}/{e['enumeration_n']}) | "
                     f"{e['multihop_correct']}/{e['multihop_n']} | {gate} |")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="agentsearch.evals.facts")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--llm", choices=("none", "fake", "routed"), default="none")
    r.add_argument("--stage-tier", default="lite", help="run tier whose `extract` stage model is used (routed)")
    r.add_argument("--gliner", action="store_true")
    r.add_argument("--gliner-model", default="urchade/gliner_medium-v2.1")
    r.add_argument("--concurrency", type=int, default=4)
    r.add_argument("--self-names", action="store_true", help="tell the model the company's name")
    r.add_argument("--limit", type=int, default=0, help="first N documents only (smoke test; no scoring)")
    r.add_argument("--cache", help="record/replay model responses in this JSON file (re-scoring at no cost)")
    r.add_argument("--variants", action="store_true",
                   help="held-out wording: rewrite labels, date and money formats and signature blocks first "
                        "(same gold); measures how much the rules tier depends on the generator's templates")
    r.add_argument("--label")
    r.add_argument("--out")
    mx = sub.add_parser("matrix")
    mx.add_argument("results", nargs="+")
    a = ap.parse_args(argv)
    if a.cmd == "run":
        sys.exit(asyncio.run(amain(a)))
    print(matrix(a.results))


if __name__ == "__main__":
    main()
