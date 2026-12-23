"""Count-equals-citations gate.

Two places enforce one invariant: a count or total that query_documents returns is backed one-to-one by cited
fact rows.

  ledger()        in the tool. After the records got their [Sn] source numbers, recount from the cited records
                  only: count == cited records, each group's count == its cited records, and each sum/min/max
                  equals the same aggregate over the cited records' values. A failure (e.g. the run's listed-source
                  cap left records without a source number) turns the tool's COUNT line into a warning and the
                  model is told not to state it as exact.
  check_answer()  in the answer verifier (agent finalize). When the answer cites a query's records and states
                  that query's count, it must cite every record behind it (the "says 7, lists 6" failure); a stated
                  amount within 2% of a returned total but not equal to it is flagged as a mis-copied total.
                  Issues are appended to the answer and recorded in the run output (`count_check`).

A ledger travels with the run's sources (on the lowest-numbered backing source, `fact_ledgers`), so the check
needs no other state.
"""
from __future__ import annotations

import re
import uuid
from decimal import Decimal, InvalidOperation
from typing import Any

from agentsearch.facts.normalize import money_in

LIST_CHECK_MAX = 60  # answers to larger enumerations may summarise; the count-vs-citations rule applies below this
_SID = re.compile(r"\[(S\d+)\]")
_INT = re.compile(r"(?<![\w.,$£€-])(\d{1,3}(?:,\d{3})+|\d+)(?![\w.,]?\d)(?!\s*%)")
_WORDS = {w: i for i, w in enumerate(
    ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen", "twenty"])}
_WORD = re.compile(r"\b(" + "|".join(_WORDS) + r")\b", re.IGNORECASE)


def _value_of(rec: Any, fld: str) -> tuple[str, Any] | None:
    vs = rec.values.get(fld) or []
    if not vs:
        return None
    v = vs[0]
    if v.kind == "money":
        return v.value[1], v.value[0]
    if v.kind == "int":
        return "", Decimal(v.value)
    if v.kind == "date":
        return "", v.value
    return None


def _aggregate(vals: dict[str, list[Any]], agg: str) -> dict[str, Any]:
    out = {}
    for cur, xs in vals.items():
        if agg == "sum":
            out[cur] = sum(xs, Decimal(0))
        elif agg == "min":
            out[cur] = min(xs)
        elif agg == "max":
            out[cur] = max(xs)
        elif agg == "avg":
            out[cur] = (sum(xs, Decimal(0)) / len(xs)).quantize(Decimal("0.01"))
    return out


def ledger(res: Any, sid_of: dict[str, str]) -> dict[str, Any]:
    """Recount a query_documents Result from its cited records. -> JSON-safe ledger with ok + problems."""
    q = res.q

    def sids(rec: Any) -> list[str]:
        return sorted({sid_of[d.doc_id] for d in rec.docs if d.doc_id in sid_of}, key=lambda s: int(s[1:]))

    rec_sids = [sids(r) for r in res.records]
    cited = [r for r, s in zip(res.records, rec_sids, strict=True) if s]
    problems = []
    if not (res.total == len(res.records) == len(cited)):
        problems.append(f"count {res.total} but {len(cited)} record(s) carry a source number")
    out: dict[str, Any] = {
        "qid": uuid.uuid4().hex[:12], "doc_type": q.doc_type, "aggregate": q.aggregate, "field": q.field,
        "group_by": q.group_by, "filters": [f.model_dump(mode="json") for f in q.filters],
        "count": res.total, "cited_records": len(cited), "record_sids": [s for s in rec_sids if s]}
    if q.aggregate in ("sum", "min", "max", "avg") and q.field:
        vals: dict[str, list[Any]] = {}
        for r in cited:
            cv = _value_of(r, q.field)
            if cv is not None:
                vals.setdefault(cv[0], []).append(cv[1])
        got = _aggregate(vals, q.aggregate)
        want = res.agg.get(q.aggregate) or {}
        if got != want:  # Decimal equality: 600 == 600.00
            problems.append(f"{q.aggregate} of {q.field} {_fmt(want)} but the cited records give {_fmt(got)}")
        out["value"] = {k: str(v) for k, v in want.items()}
        out["cited_value"] = {k: str(v) for k, v in got.items()}
    for g in res.groups:
        n = sum(1 for r in g["records"] if sids(r))
        if n != g["count"]:
            problems.append(f"group {g['key']}: count {g['count']} but {n} cited record(s)")
    out["groups"] = [{"key": g["key"], "count": g["count"]} for g in res.groups]
    out["ok"], out["problems"] = not problems, problems
    return out


def _fmt(d: dict[str, Any]) -> str:
    return " + ".join(f"{k} {v}".strip() for k, v in sorted(d.items())) or "none"


def gate_text(lg: dict[str, Any]) -> str:
    """The tool's verdict line, after its records."""
    if lg["ok"]:
        n = lg["cited_records"]
        return (f"Check: the count ({lg['count']}) equals the {n} cited record(s) above"
                + (" and the total equals the sum of their cited values." if lg.get("value") is not None else "."))
    return ("CHECK FAILED: " + "; ".join(lg["problems"]) + ". Do NOT state the count or total as exact: give the "
            "cited records, say the full count could not be backed by sources in this run, and suggest a narrower "
            "question.")


def summary(lg: dict[str, Any]) -> str:
    """One line per query for a final call: what was asked, the exact count/total, groups, the records' sources."""
    f = "; ".join(f"{x['field']} {x['op']} {x.get('value')!r}" for x in lg.get("filters") or []) or "no filter"
    out = f"- {lg['doc_type']} where {f}"
    if lg.get("group_by"):
        out += f", grouped by {lg['group_by']}"
    out += f": COUNT {lg['count']}"
    if lg.get("value"):
        out += f", {lg['aggregate']} of {lg['field']} " + " + ".join(
            f"{k} {v}".strip() for k, v in sorted(lg["value"].items()))
    if lg.get("groups"):
        out += "; groups: " + ", ".join(f"{g['key']} ({g['count']})" for g in lg["groups"][:30])
    sids = [r[0] for r in lg.get("record_sids") or [] if r]
    out += "; records: " + (" ".join(f"[{s}]" for s in sids) if sids else "none")
    if not lg.get("ok", True):
        out += " (CHECK FAILED: not every record carries a source; do not state the count as exact)"
    return out


def collect(sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen, out = set(), []
    for s in sources:
        for lg in s.get("fact_ledgers") or []:
            if lg.get("qid") not in seen:
                seen.add(lg.get("qid"))
                out.append(lg)
    return out


def stated_numbers(text: str) -> set[int]:
    out = set()
    clean = _SID.sub(" ", text)
    for m in _INT.finditer(clean):
        try:
            out.add(int(m.group(1).replace(",", "")))
        except ValueError:
            pass
    out.update(_WORDS[m.group(1).casefold()] for m in _WORD.finditer(clean))
    return out


def _amounts(text: str) -> list[tuple[Decimal, str]]:
    out = []
    for a in money_in(_SID.sub(" ", text)):
        try:
            out.append((Decimal(a[0]), a[1]))
        except (InvalidOperation, TypeError, IndexError):
            pass
    return out


def check_answer(answer: str, ledgers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Issues where the answer's counts or totals disagree with the cited query results. Empty = consistent."""
    cited = set(_SID.findall(answer or ""))
    if not cited or not ledgers:
        return []
    nums = stated_numbers(answer)
    amounts = _amounts(answer)
    issues = []
    for lg in ledgers:
        recs = [set(s) for s in lg.get("record_sids") or []]
        hit = sum(1 for s in recs if s & cited)
        if not hit:
            continue
        n = lg["count"]
        if (lg["aggregate"] in ("list", "count") and not lg.get("group_by") and n <= LIST_CHECK_MAX
                and n in nums and hit < n):
            missing = [min(s, key=lambda x: int(x[1:])) for s in recs if not s & cited]
            issues.append({"qid": lg["qid"], "issue": "count_list_mismatch", "count": n, "cited": hit,
                           "missing": missing,
                           "text": f"the answer states {n} {lg['doc_type']} record(s) but cites {hit} of them "
                                   f"(not cited: {' '.join(f'[{m}]' for m in missing[:12])})"})
        for cur, v in (lg.get("value") or {}).items():
            try:
                want = Decimal(v)
            except InvalidOperation:
                continue
            for amt, acur in amounts:
                if (not cur or not acur or acur == cur) and amt != want and want and \
                        abs(amt - want) / abs(want) < Decimal("0.02"):
                    issues.append({"qid": lg["qid"], "issue": "total_mismatch", "expected": v, "stated": str(amt),
                                   "text": f"the answer states {acur or cur} {amt:,} where the query returned "
                                           f"{cur} {want:,}"})
    return issues


def note(issues: list[dict[str, Any]]) -> str:
    return ("\n\n_Count check: " + "; ".join(i["text"] for i in issues) +
            ". The cited query results are authoritative._")
