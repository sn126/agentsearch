"""`query_documents`: filter and aggregate extracted facts (count, sum, min, max, avg, list, group by) exactly.

No model-written SQL: the tool takes a typed request; the server compiles one fixed query that always carries the
visibility predicate (acl.visible_clause: acl_set, deny wins), `NOT deleted`, and "the card is for the document's
current version". Only verified values are used unless the caller asks otherwise. Everything multi-document is
recomputed per request from what the asker can see: entity clusters (aliases), the record dedupe (copies of one
invoice number collapse), counts and totals. The count is computed here, never by the model.

Coverage comes with every answer: visible documents of the type, extracted, pending, failed, unclassified, and how
many records were excluded because a filter or aggregate field was unverified or missing, so an answer can say
when it is incomplete.
"""
from __future__ import annotations

import calendar
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from agentsearch.facts import normalize as N
from agentsearch.facts import resolve
from agentsearch.facts.schemas import SCHEMAS

QUERY_TYPES = ("invoice", "purchase_order", "contract", "security_assessment", "policy", "ticket")
MAX_DOCS = 5000  # per call; beyond this the answer says it is truncated
Op = Literal["eq", "ne", "in", "not_in", "gt", "gte", "lt", "lte", "contains", "exists", "missing"]
Scalar = str | int | float


class Filter(BaseModel):
    field: str
    op: Op = "eq"
    value: Scalar | list[Scalar] | None = None


class QueryInput(BaseModel):
    doc_type: Literal["invoice", "purchase_order", "contract", "security_assessment", "policy", "ticket"]
    filters: list[Filter] = Field(default_factory=list, max_length=8)
    aggregate: Literal["list", "count", "sum", "min", "max", "avg"] = "list"
    field: str | None = None
    group_by: str | None = None
    include_unverified: bool = False
    limit: int = Field(default=100, ge=1, le=200)

    @field_validator("filters", mode="before")
    @classmethod
    def _none_list(cls, v):
        return v or []


def fields_of(doc_type: str) -> dict[str, str]:
    return SCHEMAS[doc_type].queryable()


def validate_request(q: QueryInput) -> list[str]:
    """Model-readable problems with the request (unknown fields, wrong ops for a kind)."""
    fs = fields_of(q.doc_type)
    errs = []

    def base(f: str) -> str:
        return f.split(":", 1)[0]

    for f in q.filters:
        if f.field not in fs:
            errs.append(f"filters: unknown field {f.field!r} for {q.doc_type}; fields: {', '.join(sorted(fs))}")
        elif f.op not in ("exists", "missing") and f.value is None:
            errs.append(f"filters: {f.field} {f.op} needs a value")
    if q.aggregate in ("sum", "min", "max", "avg"):
        if not q.field:
            errs.append(f"aggregate {q.aggregate} needs `field`")
        elif q.field not in fs:
            errs.append(f"field: unknown field {q.field!r}; fields: {', '.join(sorted(fs))}")
        elif fs[q.field] not in ("money", "int") and not (q.aggregate in ("min", "max") and fs[q.field] == "date"):
            errs.append(f"aggregate {q.aggregate} needs a money or number field, {q.field} is {fs[q.field]}")
    if q.group_by:
        if base(q.group_by) not in fs:
            errs.append(f"group_by: unknown field {q.group_by!r}; fields: {', '.join(sorted(fs))}")
        elif ":" in q.group_by and (fs[base(q.group_by)] != "date" or q.group_by.split(":", 1)[1] not in
                                    ("year", "month")):
            errs.append("group_by: only date fields take a :year or :month suffix")
    return errs


# ---------------------------------------------------------------- rows -> records (pure)

@dataclass
class Val:
    kind: str
    value: Any  # str | int | Decimal | date | (Decimal, cur)
    display: str
    quote: str
    verified: bool
    extractor: str = ""
    disputed: bool = False
    cluster: str | None = None  # party: entity cluster id (per request)
    raw: str | None = None  # party/person as written
    qualifier: str | None = None  # party: role; signature: the organisation signed for
    sig_date: str | None = None  # signature: date


@dataclass
class Doc:
    doc_id: str
    version: int
    title: str
    uri: str | None
    values: dict[str, list[Val]] = field(default_factory=lambda: defaultdict(list))


@dataclass
class Record:
    key: str
    docs: list[Doc]
    values: dict[str, list[Val]]
    conflicts: list[str] = field(default_factory=list)


def _val_from_row(r: dict[str, Any]) -> Val:
    kind = r["kind"]
    v: Any = r["value_text"]
    disp = r["value_text"] or ""
    if kind == "money" and r.get("value_num") is not None:
        v = (Decimal(str(r["value_num"])).quantize(Decimal("0.01")), r.get("currency") or "")
        disp = f"{v[1]} {v[0]:,.2f}"
    elif kind == "int" and r.get("value_num") is not None:
        v = int(r["value_num"])
        disp = str(v)
    elif kind == "date" and r.get("value_date") is not None:
        v = r["value_date"]
        disp = v.isoformat()
    extra = r.get("extra") or {}
    return Val(kind, v, disp, r.get("quote") or "", bool(r["verified"]), r.get("extractor") or "",
               bool(extra.get("disputed")), raw=r["value_text"], qualifier=r.get("qualifier"),
               sig_date=extra.get("date"))


def build_docs(rows: list[dict[str, Any]], self_names: list[str] | None, domains: list[str] | None,
               include_unverified: bool) -> tuple[list[Doc], dict[str, str], str | None, dict[str, list[str]]]:
    """Fact rows (one per value) -> docs with virtual fields. -> (docs, cluster_of name, self cluster, names by
    cluster). Clusters use only the names in these (visible) rows."""
    docs: dict[str, Doc] = {}
    names: list[str] = []
    counts: dict[str, int] = defaultdict(int)
    seen_docs: set[tuple[str, str]] = set()
    for r in rows:
        d = docs.get(r["doc_id"])
        if d is None:
            d = docs[r["doc_id"]] = Doc(r["doc_id"], int(r["doc_version"]), r.get("title") or "", r.get("uri"))
        if r["field"] is None:
            continue  # a document with no facts (still counted)
        if not r["verified"] and not include_unverified:
            d.values.setdefault("__unverified__", []).append(_val_from_row(r))
            continue
        v = _val_from_row(r)
        d.values[r["field"]].append(v)
        if v.kind == "party" and v.raw:
            names.append(v.raw)
            key = (r["doc_id"], N.name_norm(v.raw))
            if key not in seen_docs:
                seen_docs.add(key)
                counts[v.raw] += 1
        if r["field"] == "signature" and r.get("qualifier"):
            names.append(r["qualifier"])
    counts["__docs__"] = sum(1 for d in docs.values() if d.values.get("party"))
    cluster_of = resolve.clusters(names + list(self_names or []))
    self_c = resolve.detect_self(cluster_of, counts, self_names, domains)
    by_cluster: dict[str, list[str]] = defaultdict(list)
    for n, c in cluster_of.items():
        if n not in (self_names or []) or counts.get(n):
            by_cluster[c].append(n)
    for d in docs.values():
        for vals in d.values.values():
            for v in vals:
                if v.kind == "party" and v.raw:
                    v.cluster = cluster_of.get(v.raw)
                    v.display = resolve.display_name(by_cluster.get(v.cluster, [v.raw])) if v.cluster else v.raw
        for p in d.values.get("party", []):
            if p.cluster is None or p.cluster != self_c:
                d.values["counterparty"].append(p)
                if p.qualifier:
                    d.values["counterparty_role"].append(Val("enum", p.qualifier, p.qualifier, p.quote, True,
                                                             p.extractor))
        for s in d.values.pop("signature", []):
            d.values["signer"].append(s)
            ob = s.qualifier
            if ob and self_c and cluster_of.get(ob) == self_c:
                d.values["our_signer"].append(s)
                dd = N.to_date(s.sig_date) if s.sig_date else None
                if dd:
                    d.values["signed_date"].append(Val("date", dd, dd.isoformat(), s.quote, True, s.extractor))
    return list(docs.values()), cluster_of, self_c, by_cluster


def records(docs: list[Doc], doc_type: str) -> list[Record]:
    """Collapse copies: documents with the same record key (invoice number, PO number, ticket id) are one record."""
    kf = SCHEMAS[doc_type].key_field
    groups: dict[str, list[Doc]] = defaultdict(list)
    for d in sorted(docs, key=lambda x: (x.title, x.doc_id)):
        kv = d.values.get(kf, []) if kf else []
        k = f"id:{N.id_key(str(kv[0].value))}" if kv else f"doc:{d.doc_id}"
        groups[k].append(d)
    out = []
    for k, ds in groups.items():
        vals: dict[str, list[Val]] = {}
        conflicts = []
        for d in ds:
            for f, vs in d.values.items():
                if f not in vals:
                    vals[f] = list(vs)
                elif f != "__unverified__" and {v.display for v in vs} != {v.display for v in vals[f]}:
                    conflicts.append(f)
        out.append(Record(k, ds, vals, sorted(set(conflicts))))
    return out


# ---------------------------------------------------------------- filters and aggregates (pure)

def _date_bounds(v: Any) -> tuple[date, date] | None:
    s = str(v).strip()
    try:
        if len(s) == 4 and s.isdigit():
            return date(int(s), 1, 1), date(int(s), 12, 31)
        if len(s) == 7 and s[4] == "-":
            y, m = int(s[:4]), int(s[5:])
            return date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])
    except ValueError:
        return None
    d = N.to_date(s)
    return (d, d) if d else None


def _num(v: Any) -> Decimal | None:
    try:
        return Decimal(str(v).replace(",", "").replace("$", "").strip())
    except Exception:
        return None


def _match_one(val: Val, op: str, q: Any, ctx: dict[str, Any]) -> bool:
    k = val.kind
    if k == "party":
        if op in ("contains",):
            return str(q).casefold() in (val.raw or "").casefold() or str(q).casefold() in val.display.casefold()
        clusters = ctx["party_clusters"](str(q))
        return val.cluster in clusters or N.name_norm(str(q)) == N.name_norm(val.raw or "")
    if k == "person":
        if op == "contains":
            return str(q).casefold() in str(val.value).casefold()
        return resolve.person_match(str(q), str(val.value))
    if k == "date":
        b = _date_bounds(q)
        if b is None or not isinstance(val.value, date):
            return False
        lo, hi = b
        return {"eq": lo <= val.value <= hi, "gt": val.value > hi, "gte": val.value >= lo,
                "lt": val.value < lo, "lte": val.value <= hi}.get(op, False)
    if k in ("money", "int"):
        x = val.value[0] if k == "money" else Decimal(val.value)
        n = _num(q)
        if n is None:
            return False
        return {"eq": x == n, "gt": x > n, "gte": x >= n, "lt": x < n, "lte": x <= n}.get(op, False)
    if k == "id":
        if op == "contains":
            return N.id_key(str(q)) in N.id_key(str(val.value))
        return N.id_key(str(q)) == N.id_key(str(val.value))
    s = str(val.value).casefold()
    if op == "contains":
        return str(q).casefold() in s
    return s == str(q).casefold().replace(" ", "_") or s == str(q).casefold()


def matches(rec: Record, f: Filter, ctx: dict[str, Any]) -> bool | None:
    """True / False, or None when the field has no usable value (excluded and counted in coverage)."""
    vals = rec.values.get(f.field, [])
    if f.op == "exists":
        return bool(vals)
    if f.op == "missing":
        return not vals
    if not vals:
        return True if f.op in ("ne", "not_in") else None  # "not X" includes records without the field
    qs = f.value if isinstance(f.value, list) else [f.value]
    if f.op in ("in", "eq"):
        return any(_match_one(v, "eq", q, ctx) for v in vals for q in qs)
    if f.op in ("ne", "not_in"):
        return not any(_match_one(v, "eq", q, ctx) for v in vals for q in qs)
    return any(_match_one(v, f.op, q, ctx) for v in vals for q in qs)


def _group_keys(rec: Record, gb: str) -> list[tuple[str, str]]:
    """(group key, label) pairs of a record; a multi-valued field puts the record in several groups."""
    base, _, part = gb.partition(":")
    vals = rec.values.get(base, [])
    if not vals:
        return [("(none)", "(none)")]
    out = []
    for v in vals:
        if v.kind == "party":
            out.append((v.cluster or v.display, v.display))
        elif v.kind == "person":
            k = " ".join(N.person_tokens(str(v.value)))
            out.append((k, str(v.value)))
        elif v.kind == "date" and part:
            s = v.value.isoformat()[: 4 if part == "year" else 7]
            out.append((s, s))
        else:
            out.append((v.display.casefold(), v.display))
    return list(dict.fromkeys(out))


def _agg(recs: list[Record], agg: str, fld: str | None) -> dict[str, Any]:
    out: dict[str, Any] = {"count": len(recs)}
    if agg in ("sum", "min", "max", "avg") and fld:
        by_cur: dict[str, list[Any]] = defaultdict(list)
        missing = 0
        for r in recs:
            vs = r.values.get(fld, [])
            if not vs:
                missing += 1
                continue
            v = vs[0]
            if v.kind == "money":
                by_cur[v.value[1]].append(v.value[0])
            elif v.kind == "int":
                by_cur[""].append(Decimal(v.value))
            elif v.kind == "date":
                by_cur[""].append(v.value)
        res = {}
        for cur, xs in by_cur.items():
            if agg == "sum":
                res[cur] = sum(xs, Decimal(0))
            elif agg == "min":
                res[cur] = min(xs)
            elif agg == "max":
                res[cur] = max(xs)
            else:
                res[cur] = (sum(xs, Decimal(0)) / len(xs)).quantize(Decimal("0.01"))
        out[agg] = res
        out["missing_value"] = missing
        out["argmax"] = None
        if agg in ("max", "min") and len(by_cur) == 1:
            target = next(iter(res.values()))
            out["at"] = [r for r in recs if r.values.get(fld) and
                         (r.values[fld][0].value[0] if r.values[fld][0].kind == "money" else
                          r.values[fld][0].value if r.values[fld][0].kind == "date" else
                          Decimal(r.values[fld][0].value)) == target]
    return out


@dataclass
class Result:
    q: QueryInput
    records: list[Record]
    total: int
    agg: dict[str, Any]
    groups: list[dict[str, Any]]
    excluded: dict[str, int]
    coverage: dict[str, Any]
    notes: list[str]
    self_name: str | None = None


def run(q: QueryInput, rows: list[dict[str, Any]], coverage: dict[str, Any], self_names: list[str] | None = None,
        domains: list[str] | None = None) -> Result:
    docs, cluster_of, self_c, by_cluster = build_docs(rows, self_names, domains, q.include_unverified)
    recs = records(docs, q.doc_type)
    names = list(cluster_of)

    cache: dict[str, set[str]] = {}

    def party_clusters(s: str) -> set[str]:
        if s not in cache:
            cache[s] = {cluster_of[n] for n in names if resolve.rule_match(s, n)}
        return cache[s]

    ctx = {"party_clusters": party_clusters}
    excluded: dict[str, int] = defaultdict(int)
    kept = []
    for r in recs:
        ok = True
        for f in q.filters:
            m = matches(r, f, ctx)
            if m is None:
                excluded[f.field] += 1
                ok = False
                break
            if not m:
                ok = False
                break
        if ok:
            kept.append(r)
    notes = []
    n_copies = sum(len(r.docs) - 1 for r in kept)
    if n_copies:
        notes.append(f"{n_copies} duplicate document copies were collapsed into their records (same "
                     f"{SCHEMAS[q.doc_type].key_field}).")
    conflicts = [r for r in kept if r.conflicts]
    if conflicts:
        notes.append(f"{len(conflicts)} record(s) have copies that disagree on: "
                     f"{', '.join(sorted({c for r in conflicts for c in r.conflicts}))}.")
    groups = []
    if q.group_by:
        gmap: dict[str, list[Record]] = defaultdict(list)
        labels: dict[str, str] = {}
        for r in kept:
            for k, lab in _group_keys(r, q.group_by):
                gmap[k].append(r)
                labels.setdefault(k, lab)
        for k, rs in gmap.items():
            g = {"key": labels[k], "records": rs, **_agg(rs, q.aggregate, q.field)}
            if q.group_by.split(":")[0] in ("counterparty", "party") or fields_of(q.doc_type).get(q.group_by) == "party":
                al = sorted({v.raw for r in rs for v in r.values.get(q.group_by, []) if v.raw and
                             (v.cluster or v.display) == k} - {labels[k]})
                if al:
                    g["aliases"] = al
            groups.append(g)
        groups.sort(key=lambda g: (-len(g["records"]), g["key"]))
        if any(len(_group_keys(r, q.group_by)) > 1 for r in kept):
            notes.append("Some records belong to more than one group (several values of the group field); group "
                         "counts can add up to more than the total.")
    agg = _agg(kept, q.aggregate, q.field)
    if agg.get("missing_value"):
        excluded[q.field or ""] += agg["missing_value"]
    unverified = sum(1 for d in docs if d.values.get("__unverified__"))
    cov = dict(coverage)
    cov["records_excluded_unverified_or_missing"] = dict(excluded)
    cov["documents_with_unverified_values"] = unverified
    cov["disputed_values"] = sum(1 for d in docs for vs in d.values.values() for v in vs if v.disputed)
    self_name = resolve.display_name(by_cluster[self_c]) if self_c and by_cluster.get(self_c) else None
    return Result(q, kept, len(kept), agg, groups, dict(excluded), cov, notes, self_name)


# ---------------------------------------------------------------- formatting for the model

def _fmt_num(x: Any, cur: str = "") -> str:
    if isinstance(x, date):
        return x.isoformat()
    if isinstance(x, Decimal):
        s = f"{x:,.2f}" if cur else (f"{x:,.2f}".rstrip("0").rstrip(".") if x % 1 else f"{int(x):,}")
        return f"{cur} {s}".strip()
    return str(x)


def _fmt_agg(a: dict[str, Any], agg: str, fld: str | None) -> str:
    if agg not in ("sum", "min", "max", "avg") or not fld:
        return ""
    parts = [_fmt_num(v, cur) for cur, v in sorted(a.get(agg, {}).items())]
    return f"{agg} of {fld}: " + (" + ".join(parts) if parts else "none")


def coverage_line(cov: dict[str, Any], doc_type: str) -> str:
    bits = [f"{cov.get('extracted', 0)} of {cov.get('typed', 0)} visible {doc_type} document(s) extracted"]
    if cov.get("pending"):
        bits.append(f"{cov['pending']} visible document(s) of any type not yet classified or extracted")
    if cov.get("failed"):
        bits.append(f"{cov['failed']} {doc_type} extraction(s) failed")
    if cov.get("unclassified"):
        bits.append(f"{cov['unclassified']} visible document(s) could not be classified")
    ex = cov.get("records_excluded_unverified_or_missing") or {}
    if ex:
        bits.append("records left out because the field was missing or unverified: " +
                    ", ".join(f"{k} {v}" for k, v in sorted(ex.items()) if k))
    if cov.get("disputed_values"):
        bits.append(f"{cov['disputed_values']} value(s) where extractors disagreed")
    complete = (not cov.get("pending") and not cov.get("failed") and not cov.get("unclassified") and not ex
                and cov.get("extracted", 0) == cov.get("typed", 0))
    return ("Coverage: " + "; ".join(bits) + "." +
            ("" if complete else " The result may be INCOMPLETE: say so in the answer."))


def _row_text(r: Record, doc_type: str, sids: list[str]) -> str:
    fs = SCHEMAS[doc_type]
    bits = []
    order = [f.name for f in fs.fields] + (["counterparty", "our_signer", "signed_date"] if fs.signatures else [])
    for f in order:
        vs = r.values.get(f)
        if not vs:
            continue
        shown = []
        for v in vs[:3]:
            s = v.display
            if v.kind == "party" and v.raw and v.raw != v.display:
                s += f' (as "{v.raw}")'
            shown.append(s)
        bits.append(f"{f}: {'; '.join(dict.fromkeys(shown))}")
    head = " ".join(f"[{s}]" for s in sids)
    copies = f" ({len(r.docs)} copies)" if len(r.docs) > 1 else ""
    return f"{head} {r.docs[0].title}{copies} · " + " · ".join(bits)


def format_result(res: Result, sid_of: dict[str, str], limit: int) -> str:
    q = res.q
    lines = []
    if q.group_by:
        lines.append(f"{res.total} {q.doc_type} record(s) match, in {len(res.groups)} group(s) by {q.group_by}. "
                     f"{_fmt_agg(res.agg, q.aggregate, q.field)}".strip())
        for g in res.groups:
            sids = sorted({sid_of[d.doc_id] for r in g["records"] for d in r.docs if d.doc_id in sid_of},
                          key=lambda s: int(s[1:]))
            al = f" (also written: {', '.join(g['aliases'])})" if g.get("aliases") else ""
            agg = _fmt_agg(g, q.aggregate, q.field)
            lines.append(f"- {g['key']}{al}: count {g['count']}" + (f", {agg}" if agg else "") +
                         f" {' '.join(f'[{s}]' for s in sids)}")
    else:
        agg = _fmt_agg(res.agg, q.aggregate, q.field)
        lines.append(f"COUNT: {res.total} {q.doc_type} record(s) match (exact count over the extracted, verified "
                     f"facts)." + (f" {agg.upper()[:3]}{agg[3:]}." if agg else ""))
        if res.agg.get("at"):
            lines.append("At that value: " + ", ".join(
                f"{r.docs[0].title} [{sid_of.get(r.docs[0].doc_id, '?')}]" for r in res.agg["at"]))
    if q.aggregate != "count" or q.group_by:
        shown = res.records[:limit]
        if shown:
            lines.append("Records:" if len(shown) == res.total else
                         f"Records (first {len(shown)} of {res.total}):")
            for r in shown:
                sids = [sid_of[d.doc_id] for d in r.docs if d.doc_id in sid_of]
                lines.append("- " + _row_text(r, q.doc_type, sids))
    if res.self_name:
        lines.append(f"(Our organisation, excluded from counterparty: {res.self_name}.)")
    lines.extend(res.notes)
    lines.append(coverage_line(res.coverage, q.doc_type))
    lines.append("Use COUNT and the totals above as the exact answer; list exactly these records. Cite records by "
                 "their [Sn] markers.")
    return "\n".join(lines)


# ---------------------------------------------------------------- SQL (visibility always applied)

def rows_sql() -> str:
    """One row per stored value of the visible, current, extracted documents of the type (and one row with a NULL
    field for an extracted document without values), for at most MAX_DOCS documents.
    Params: (principals, doc_type, connector_ids|None x2, cap)."""
    from agentsearch.acl import visible_clause

    return f"""
        WITH v AS (
          SELECT d.tenant_id, d.id, d.version, d.title, d.uri
            FROM document d
            JOIN doc_card c ON c.tenant_id = d.tenant_id AND c.doc_id = d.id AND c.doc_version = d.version
           WHERE NOT d.deleted AND {visible_clause('d')} AND c.doc_type = %s AND c.status = 'ok'
             AND (%s::text[] IS NULL OR d.connector_id::text = ANY(%s::text[]))
           ORDER BY d.id LIMIT %s)
        SELECT v.id AS doc_id, v.version AS doc_version, v.title, v.uri, f.field, f.kind, f.value_text,
               f.value_num, f.value_date, f.currency, f.qualifier, f.extra, f.quote, f.verified, f.extractor
          FROM v LEFT JOIN fact f ON f.tenant_id = v.tenant_id AND f.doc_id = v.id AND f.doc_version = v.version
         ORDER BY v.id, f.field, f.ordinal"""


def coverage_sql() -> str:
    """Params: (doc_type x4, principals, connector_ids|None x2)."""
    from agentsearch.acl import visible_clause

    return f"""
        SELECT count(*) AS visible,
               count(*) FILTER (WHERE c.doc_version = d.version AND c.doc_type = %s) AS typed,
               count(*) FILTER (WHERE c.doc_version = d.version AND c.doc_type = %s AND c.status = 'ok') AS extracted,
               count(*) FILTER (WHERE c.doc_version = d.version AND c.doc_type = %s AND c.status = 'failed') AS failed,
               count(*) FILTER (WHERE c.doc_id IS NULL OR c.doc_version <> d.version OR c.status = 'pending')
                 AS pending,
               count(*) FILTER (WHERE c.doc_version = d.version AND c.status = 'unclassified') AS unclassified,
               max(c.extractor) FILTER (WHERE c.doc_version = d.version AND c.doc_type = %s) AS extractor
          FROM document d
          LEFT JOIN doc_card c ON c.tenant_id = d.tenant_id AND c.doc_id = d.id
         WHERE NOT d.deleted AND {visible_clause('d')}
           AND (%s::text[] IS NULL OR d.connector_id::text = ANY(%s::text[]))"""


async def load(conn, p, q: QueryInput, connector_ids: list[str] | None = None
               ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Visible fact rows and coverage for principal p (tenant connection: RLS confines it to the tenant)."""
    ps = sorted(p.principals)
    if not ps:
        return [], {"visible": 0, "typed": 0, "extracted": 0, "failed": 0, "pending": 0, "unclassified": 0}
    cids = [str(c) for c in connector_ids] if connector_ids is not None else None
    t = q.doc_type
    cov = await (await conn.execute(coverage_sql(), (t, t, t, t, ps, cids, cids))).fetchone()
    rows = await (await conn.execute(rows_sql(), (ps, t, cids, cids, MAX_DOCS + 1))).fetchall()
    cov = dict(cov)
    if len({r["doc_id"] for r in rows}) > MAX_DOCS:
        cov["truncated_at"] = MAX_DOCS
        keep = sorted({r["doc_id"] for r in rows})[:MAX_DOCS]
        rows = [r for r in rows if r["doc_id"] in set(keep)]
    return [dict(r) for r in rows], cov
