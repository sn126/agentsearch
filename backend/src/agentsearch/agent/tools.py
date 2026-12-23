"""Agent tools: schemas offered to the model and their execution as the run's principal.

Sources are numbered S1..Sn per run, one sid per document, stable for the whole run: the workflow holds the
source list and passes it to every tool call, which returns the updated list.

Budget: a document found by `list_documents` gets a sid at once, so the model can cite it by title,
but it is marked `listed` and does not count against the tier's `max_sources` ("sources read") until `search` or
`extract` returns its content. Listed-only sources have their own per-run cap, MAX_LISTED. Counters:
sources_considered counts every result and listed row returned; sources_read counts sources whose content the
model has seen; sources_listed counts sources seen by title only.
"""
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field, ValidationError

from agentsearch.agent.listing import LIST_CAP, TYPE_PATTERNS
from agentsearch.types import Mode

MAX_LISTED = 400  # listed-only sources per run (each costs ~20 tokens in a tool result, nothing else)

SEARCH_TOOL = {
    "name": "search",
    "description": (
        "Search the user's company documents (only documents this user may read). Call this before answering "
        "any question about company facts, documents, people, projects or numbers. Give a natural-language "
        "objective saying what you need, plus up to 5 short keyword queries for recall. Returns numbered "
        "sources [Sn] with excerpts chosen for the objective."),
    "input_schema": {
        "type": "object",
        "properties": {
            "objective": {"type": "string", "description": "What you are looking for, in natural language."},
            "queries": {"type": "array", "items": {"type": "string"}, "maxItems": 5,
                        "description": "Keyword queries for lexical recall (0-5)."},
            "mode": {"type": "string", "enum": ["fast", "balanced", "deep"],
                     "description": "Optional. deep returns longer excerpts; fast is quicker."},
        },
        "required": ["objective"],
    },
}

EXTRACT_TOOL = {
    "name": "extract",
    "description": (
        "Read more of specific documents. Call this when a search excerpt is too short to answer. Pass source "
        "ids (e.g. \"S2\") or document ids, and an objective to get the most relevant passages."),
    "input_schema": {
        "type": "object",
        "properties": {
            "doc_ids": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 20,
                        "description": "Source ids like S2, or document ids."},
            "objective": {"type": "string", "description": "What to look for in these documents."},
        },
        "required": ["doc_ids"],
    },
}


LIST_TOOL = {
    "name": "list_documents",
    "description": (
        "List EVERY document this user may read whose title matches, without reading contents. Use it for "
        "enumeration questions: \"list all\", \"every\", \"how many ... ever\", inventories of customers, "
        "contracts, invoices, agreements, vendors. Returns all matches (newest first, up to "
        f"{LIST_CAP}) as numbered sources [Sn] with title, source and modified date, plus the exact total. "
        "Titles only: then `extract` the relevant sources to read them."),
    "input_schema": {
        "type": "object",
        "properties": {
            "title_terms": {"type": "array", "items": {"type": "string"}, "maxItems": 10,
                            "description": "Words or short phrases to find in titles. A document matches if any "
                                           "term matches; all words of a phrase must appear. Case-insensitive, "
                                           "singular and plural both match. Empty: list all documents."},
            "source": {"type": "string", "description": "Optional. Only this source: 'gdrive' or 'files', or a "
                                                        "connected source's name."},
            "modified_after": {"type": "string", "format": "date",
                               "description": "Optional. YYYY-MM-DD: modified on or after this day."},
            "modified_before": {"type": "string", "format": "date",
                                "description": "Optional. YYYY-MM-DD: modified on or before this day."},
            "type": {"type": "string", "enum": sorted(TYPE_PATTERNS),
                     "description": "Optional. Only this kind of file."},
        },
    },
}


def _query_fields_help() -> str:
    from agentsearch.facts.query import QUERY_TYPES
    from agentsearch.facts.schemas import SCHEMAS

    out = []
    for t in QUERY_TYPES:
        bits = []
        for f, k in SCHEMAS[t].queryable().items():
            fd = SCHEMAS[t].field(f)
            vals = f" ({'|'.join(fd.values)})" if fd is not None and fd.values else ""
            if f == "counterparty_role":
                vals = " (customer|supplier|client|controller|processor|other)"
            bits.append(f"{f}:{k}{vals}")
        out.append(f"{t}: " + ", ".join(bits))
    return "\n".join(out)


QUERY_TOOL = {
    "name": "query_documents",
    "description": (
        "Count, sum, list or group documents of one type by fields extracted from their contents: exact, computed "
        "by the server over EVERY document of that type this user may read (not a search sample). Use it first for "
        "\"how many\", \"list all / every / which\", totals, largest/smallest, \"by customer\" questions over "
        "invoices, purchase orders, contracts (NDA, MSA, pilot, SOW, DPA), security assessments, policies and "
        "tickets. Types and their fields (field:kind):\n" + _query_fields_help() + "\n"
        "counterparty = a party other than our own organisation; our_signer = the person who signed for us. "
        "Filter ops: eq, ne, in, not_in, gt, gte, lt, lte, contains, exists, missing. Dates take YYYY, YYYY-MM or "
        "YYYY-MM-DD (eq 2025 = during 2025; lt 2025 = before 2025). Party names match their variants and "
        "acronyms (\"IPG\" = \"Ivybridge Pharmacy Group\"). ne / not_in also match records without the field. "
        "Several filters are ANDed; for OR across fields, call again. Duplicate copies of one invoice/PO number "
        "count once. The result states the exact COUNT and totals (use them as given, never recount), one row per "
        "record with its [Sn] source, and coverage: when coverage says the result may be incomplete, say so and "
        "check the rest with list_documents or search."),
    "input_schema": {
        "type": "object",
        "properties": {
            "doc_type": {"type": "string", "enum": ["invoice", "purchase_order", "contract", "security_assessment",
                                                    "policy", "ticket"]},
            "filters": {"type": "array", "maxItems": 8, "items": {
                "type": "object", "properties": {
                    "field": {"type": "string"},
                    "op": {"type": "string", "enum": ["eq", "ne", "in", "not_in", "gt", "gte", "lt", "lte",
                                                      "contains", "exists", "missing"]},
                    "value": {"anyOf": [{"type": "string"}, {"type": "number"},
                                        {"type": "array", "items": {"anyOf": [{"type": "string"},
                                                                              {"type": "number"}]}}]}},
                "required": ["field", "op"]}},
            "aggregate": {"type": "string", "enum": ["list", "count", "sum", "min", "max", "avg"],
                          "description": "Default list (records plus the count)."},
            "field": {"type": "string", "description": "The money or number field for sum/min/max/avg."},
            "group_by": {"type": "string", "description": "A field to group by (dates: field:year or field:month)."},
            "limit": {"type": "integer", "description": "Records to show (1-200, default 100); counts and totals "
                                                        "always cover every match."},
        },
        "required": ["doc_type"],
    },
}


def tool_defs(eager_input_streaming: bool = True) -> list[dict[str, Any]]:
    """Client tools in a fixed order (stable prompt-cache prefix). `web_search` is off in the MVP."""
    tools = [dict(SEARCH_TOOL), dict(EXTRACT_TOOL), dict(LIST_TOOL), dict(QUERY_TOOL)]
    if eager_input_streaming:
        for t in tools:
            t["eager_input_streaming"] = True
    return tools


class SearchInput(BaseModel):
    objective: str = Field(min_length=1)
    queries: list[str] = Field(default_factory=list, max_length=5)
    mode: Mode | None = None


class ExtractInput(BaseModel):
    doc_ids: list[str] = Field(min_length=1, max_length=20)
    objective: str | None = None


class ListInput(BaseModel):
    title_terms: list[str] = Field(default_factory=list, max_length=10)
    source: str | None = None
    modified_after: date | None = None
    modified_before: date | None = None
    type: Literal["document", "spreadsheet", "presentation", "pdf"] | None = None


# ---------------------------------------------------------------- source numbering (pure)


class SourceBook:
    def __init__(self, sources: list[dict[str, Any]] | None = None, max_sources: int = 64,
                 max_listed: int = MAX_LISTED):
        self.sources = [dict(s) for s in (sources or [])]
        self.max_sources = max_sources
        self.max_listed = max_listed
        self._by_doc = {s["doc_id"]: s for s in self.sources}
        self._by_sid = {s["sid"]: s for s in self.sources}

    @property
    def n_read(self) -> int:
        return sum(1 for s in self.sources if not s.get("listed"))

    @property
    def n_listed(self) -> int:
        return len(self.sources) - self.n_read

    def add(self, doc_id: str, doc_version: int, chunk_ids: list[str], title: str, uri: str | None,
            excerpt: str) -> tuple[dict[str, Any] | None, bool]:
        """A source whose content the model sees. -> (source or None when the tier's source cap is reached,
        is_new_or_newly_read: True when the caller should emit a `source` event)."""
        s = self._by_doc.get(doc_id)
        if s is not None and s.get("listed"):  # listed by title earlier: reading it now spends the budget
            if self.n_read >= self.max_sources:
                return None, False
            s.pop("listed", None)
            s.update(doc_version=max(int(doc_version), s["doc_version"]), chunk_ids=list(chunk_ids),
                     excerpt=excerpt, title=title or s["title"], uri=uri or s.get("uri"))
            return s, True
        if s is not None:
            if doc_version > s["doc_version"]:
                s.update(doc_version=doc_version, chunk_ids=list(chunk_ids), excerpt=excerpt, title=title)
            else:
                s["chunk_ids"] = list(dict.fromkeys([*s["chunk_ids"], *chunk_ids]))
                if len(excerpt) > len(s.get("excerpt") or ""):
                    s["excerpt"] = excerpt
            return s, False
        if self.n_read >= self.max_sources:
            return None, False
        return self._new(doc_id, doc_version, chunk_ids, title, uri, excerpt), True

    def add_listed(self, doc_id: str, doc_version: int, title: str, uri: str | None,
                   meta: dict[str, Any]) -> tuple[dict[str, Any] | None, bool]:
        """A document seen by title only (list_documents). An existing source keeps its sid and state.
        -> (source or None when the listed cap is reached, is_new)."""
        s = self._by_doc.get(doc_id)
        if s is not None:
            return s, False
        if self.n_listed >= self.max_listed:
            return None, False
        s = self._new(doc_id, doc_version, [], title, uri, "")
        s.update(listed=True, **meta)
        return s, True

    def add_facts(self, doc_id: str, doc_version: int, title: str, uri: str | None,
                  excerpt: str) -> tuple[dict[str, Any] | None, bool]:
        """A document known through its extracted facts (query_documents): listed (no read budget), with the
        verified values and their quotes as its excerpt. An existing source keeps its sid and state."""
        s = self._by_doc.get(doc_id)
        if s is not None:
            if s.get("listed") and not s.get("excerpt"):
                s["excerpt"], s["facts"] = excerpt, True
            return s, False
        if self.n_listed >= self.max_listed:
            return None, False
        s = self._new(doc_id, doc_version, [], title, uri, excerpt)
        s.update(listed=True, facts=True)
        return s, True

    def _new(self, doc_id, doc_version, chunk_ids, title, uri, excerpt) -> dict[str, Any]:
        s = {"sid": f"S{len(self.sources) + 1}", "doc_id": doc_id, "doc_version": int(doc_version),
             "chunk_ids": list(chunk_ids), "title": title or doc_id, "uri": uri, "excerpt": excerpt}
        self.sources.append(s)
        self._by_doc[doc_id] = s
        self._by_sid[s["sid"]] = s
        return s

    def resolve(self, ref: str) -> str:
        ref = ref.strip()
        s = self._by_sid.get(ref.strip("[]").upper())
        return s["doc_id"] if s else ref


def format_listing(entries: list[dict[str, Any]], total: int, note: str = "") -> str:
    """Compact rows for list_documents: one line per document, no bodies."""
    if not entries:
        return note or "No documents match."
    shown = len(entries)
    head = (f"{total} matching document(s), all listed below (newest first)." if shown >= total else
            f"{total} matching documents; the newest {shown} are listed. Narrow the terms or the date range to "
            f"see the rest.")
    lines = [head, "Titles only: contents not read. `extract` sources to read them."]
    for s in entries:
        bits = [s.get("title") or s["doc_id"], s.get("source_label") or "", s.get("modified") and
                f"modified {s['modified']}", "" if s.get("listed") else "already read"]
        lines.append(f"[{s['sid']}] " + " · ".join(b for b in bits if b))
    text = "\n".join(lines)
    return f"{text}\n\n{note}" if note else text


def format_tool_result(entries: list[dict[str, Any]], note: str = "") -> str:
    if not entries:
        return note or "No results."
    parts = []
    for s in entries:
        head = f"[{s['sid']}] {s.get('title') or s['doc_id']} (doc_id: {s['doc_id']})"
        parts.append(f"{head}\n{s.get('excerpt') or ''}".strip())
    text = "\n\n".join(parts)
    return f"{text}\n\n{note}" if note else text


# ---------------------------------------------------------------- execution (dependency seams)


async def _search(p, req):
    from agentsearch.retrieval import search
    return await search(p, req)


async def _extract(p, req):
    from agentsearch.retrieval import extract
    return await extract(p, req)


async def _list_documents(p, q):
    from agentsearch.agent.listing import list_documents
    return await list_documents(p, q)


async def _query_documents(p, q, connector_ids=None):
    from agentsearch import db
    from agentsearch.facts import query as fq
    from agentsearch.facts.store import settings_of

    async with db.tenant_conn(p.tenant_id) as conn:
        rows, cov = await fq.load(conn, p, q, connector_ids)
        st = await settings_of(conn, str(p.tenant_id))
    return fq.run(q, rows, cov, st["self_names"] or None, st["domains"])


async def _principal(tenant_id, user_id):
    from agentsearch.auth import principal_for_user
    return await principal_for_user(UUID(str(tenant_id)), UUID(str(user_id)))


async def _emit(run_id, type_, data) -> int:
    from agentsearch import runlog
    return await runlog.append(run_id, type_, data)


async def _record(tenant_id, run_id, rows: list[tuple[str, str, int]], role: str) -> None:
    if not rows:
        return
    from agentsearch import db
    async with db.tenant_conn(tenant_id) as conn, conn.cursor() as cur:
        await cur.executemany(
            """INSERT INTO run_retrieval (tenant_id, run_id, chunk_id, role, doc_id, doc_version)
                   VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
            [(str(tenant_id), str(run_id), ch, role, d, v) for ch, d, v in rows])


@dataclass
class ToolDeps:
    search: Callable[..., Awaitable[Any]] = _search
    extract: Callable[..., Awaitable[Any]] = _extract
    list_documents: Callable[..., Awaitable[Any]] = _list_documents
    query_documents: Callable[..., Awaitable[Any]] = _query_documents
    principal: Callable[..., Awaitable[Any]] = _principal
    emit: Callable[..., Awaitable[int]] = _emit
    record: Callable[..., Awaitable[None]] = _record
    extra: dict[str, Any] = field(default_factory=dict)


DEPS = ToolDeps()


def _error_result(tool_use_id: str, message: str) -> dict[str, Any]:
    return {"type": "tool_result", "tool_use_id": tool_use_id, "is_error": True, "content": message}


def _validation_errors(e: ValidationError, limit: int = 5) -> list[str]:
    """Short, model-readable reasons, e.g. "doc_ids: List should have at most 20 items after validation, not 25"."""
    out = []
    for err in e.errors()[:limit]:
        loc = ".".join(str(x) for x in err.get("loc", ())) or "input"
        out.append(f"{loc}: {err.get('msg', 'invalid')}")
    return out


def _ms(t0: float) -> float:
    return round((time.perf_counter() - t0) * 1000, 1)


async def execute_tool(ctx: dict[str, Any], tool_use: dict[str, Any], sources: list[dict[str, Any]],
                       counters: dict[str, int], step: int, deps: ToolDeps | None = None) -> dict[str, Any]:
    """Run one tool_use as the run's principal (recomputed now). ctx: run_id, tenant_id, user_id, tier,
    max_sources, search_mode, connector_ids. Returns {tool_result, sources, counters, index_generation, summary}.
    The `tool_result` event carries `duration_ms` (whole tool call) and, for search, `timing` (the search
    pipeline's stage timings in ms: recall, acl_check, rerank, excerpts, total)."""
    from agentsearch import tracing

    name = tool_use.get("name")
    with tracing.span(f"execute_tool {name}", "internal", **{
            "gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": name,
            "gen_ai.tool.call.id": tool_use.get("id"), "gen_ai.tool.type": "function",
            "agentsearch.run_id": str(ctx.get("run_id")), "agentsearch.step": step}) as span:
        out = await _execute_tool(ctx, tool_use, sources, counters, step, deps)
        summ = out.get("summary") or {}
        span.set_attributes({"agentsearch.tool.duration_ms": summ.get("duration_ms"),
                             "agentsearch.tool.results": len(summ.get("sids") or []),
                             "agentsearch.tool.error": summ.get("error")})
        for k, v in (summ.get("timing") or {}).items():
            span.set_attribute(f"agentsearch.search.{k}_ms", v)
        return out


async def _execute_tool(ctx: dict[str, Any], tool_use: dict[str, Any], sources: list[dict[str, Any]],
                        counters: dict[str, int], step: int, deps: ToolDeps | None = None) -> dict[str, Any]:
    from agentsearch.types import ExtractRequest, SearchRequest

    t0 = time.perf_counter()
    d = deps or DEPS
    run_id, tid, tuid = ctx["run_id"], ctx["tenant_id"], tool_use["id"]
    name, raw = tool_use.get("name"), tool_use.get("input")
    book = SourceBook(sources, ctx.get("max_sources", 64))
    counters = {"sources_considered": 0, "sources_read": 0, **(counters or {})}
    await d.emit(run_id, "tool_call", {"id": tuid, "name": name, "input": raw, "step": step})
    index_generation = None

    def done(result: dict[str, Any], summary: dict[str, Any]) -> dict[str, Any]:
        return {"tool_result": result, "sources": book.sources, "counters": counters,
                "index_generation": index_generation, "summary": summary}

    try:
        if name == "search":
            inp = SearchInput.model_validate(raw)
        elif name == "extract":
            inp = ExtractInput.model_validate(raw)
        elif name == "list_documents":
            inp = ListInput.model_validate(raw or {})
        elif name == "query_documents":
            from agentsearch.facts.query import QueryInput, validate_request
            inp = QueryInput.model_validate(raw or {})
            inp.include_unverified = False  # unverified values never back an exact answer (evals only)
            problems = validate_request(inp)
            if problems:
                res = _error_result(tuid, json.dumps({"errors": problems}))
                ms = _ms(t0)
                await d.emit(run_id, "tool_result", {"id": tuid, "name": name, "error": "invalid_input",
                                                     "step": step, "duration_ms": ms})
                return done(res, {"error": "invalid_input", "duration_ms": ms})
        else:
            res = _error_result(tuid, f"unknown tool {name!r}")
            ms = _ms(t0)
            await d.emit(run_id, "tool_result", {"id": tuid, "name": name, "error": "unknown_tool", "step": step,
                                                 "duration_ms": ms})
            return done(res, {"error": "unknown_tool", "duration_ms": ms})
    except ValidationError as e:
        # eager input streaming: the server does not validate tool inputs, so we do (spec + SDK guidance). Say what
        # is wrong: given only its own input back, Sonnet repeated the same call (25 doc_ids for extract, max 20).
        res = _error_result(tuid, json.dumps({"INVALID_JSON": json.dumps(raw, default=str),
                                              "errors": _validation_errors(e)}))
        ms = _ms(t0)
        await d.emit(run_id, "tool_result", {"id": tuid, "name": name, "error": "invalid_input", "step": step,
                                             "duration_ms": ms})
        return done(res, {"error": "invalid_input", "duration_ms": ms})

    p = await d.principal(tid, ctx["user_id"])
    shown: list[dict[str, Any]] = []
    omitted = 0
    timing: dict[str, float] | None = None
    if name == "list_documents":
        return done(*await _run_listing(d, ctx, tuid, inp, p, book, counters, step, t0))
    if name == "query_documents":
        return done(*await _run_query(d, ctx, tuid, inp, p, book, counters, step, t0))
    if name == "search":
        req = SearchRequest(objective=inp.objective, queries=inp.queries[:5],
                            mode=inp.mode or ctx.get("search_mode", "balanced"),
                            max_results=8, connector_ids=ctx.get("connector_ids"))
        resp = await d.search(p, req)
        index_generation = resp.index_generation
        timing = dict(getattr(resp, "timings_ms", None) or {}) or None
        rows: list[tuple[str, str, int]] = []
        counters["sources_considered"] += len(resp.results)
        for r in resp.results:
            s, new = book.add(r.doc_id, r.doc_version, r.chunk_ids, r.title, r.uri, r.excerpt)
            if s is None:
                omitted += 1
                continue
            shown.append({**s, "excerpt": r.excerpt})
            rows.extend((ch, r.doc_id, r.doc_version) for ch in r.chunk_ids)
            if new:
                await d.emit(run_id, "source", {k: s[k] for k in ("sid", "doc_id", "doc_version", "chunk_ids",
                                                                   "title", "uri", "excerpt")})
        await d.record(tid, run_id, rows, "candidate")
    else:
        doc_ids = list(dict.fromkeys(book.resolve(x) for x in inp.doc_ids))
        results = await d.extract(p, ExtractRequest(doc_ids=doc_ids, objective=inp.objective, full=False))
        for r in results:
            if r.status != "ok":
                continue
            s, new = book.add(r.doc_id, r.doc_version or 0, [], r.title or r.doc_id, r.uri, (r.content or "")[:2000])
            if s is None:
                omitted += 1
                continue
            shown.append({**s, "excerpt": r.content or ""})
            if new:
                await d.emit(run_id, "source", {k: s[k] for k in ("sid", "doc_id", "doc_version", "chunk_ids",
                                                                   "title", "uri", "excerpt")})
        missing = [x for x in doc_ids if x not in {r.doc_id for r in results if r.status == "ok"}]
        omitted_note = f"Not found or not readable: {', '.join(missing)}." if missing else ""
    note = f"{omitted} more result(s) omitted: this run's source limit is reached." if omitted else ""
    if name == "extract" and omitted_note:
        note = (note + " " + omitted_note).strip()
    sids = [s["sid"] for s in shown]
    result = {"type": "tool_result", "tool_use_id": tuid, "content": format_tool_result(shown, note)}
    ms = _ms(t0)
    summary: dict[str, Any] = {"sids": sids, "omitted": omitted, "duration_ms": ms}
    ev: dict[str, Any] = {"id": tuid, "name": name, "sids": sids, "omitted": omitted, "step": step, "duration_ms": ms}
    if timing:
        ev["timing"] = summary["timing"] = timing
    await d.emit(run_id, "tool_result", ev)
    await _progress(d, run_id, book, counters, step)
    return done(result, summary)


_SOURCE_EVENT_KEYS = ("sid", "doc_id", "doc_version", "chunk_ids", "title", "uri", "excerpt")


async def _progress(d: ToolDeps, run_id: str, book: SourceBook, counters: dict[str, int], step: int) -> None:
    # sources_considered: results and listed rows returned so far; sources_read: distinct docs whose content was
    # shown to the model (counts against the tier's max_sources); sources_listed: docs seen by title only
    counters["sources_read"] = book.n_read
    counters["sources_listed"] = book.n_listed
    await d.emit(run_id, "progress", {**counters, "step": step})


async def _run_listing(d: ToolDeps, ctx: dict[str, Any], tuid: str, inp: ListInput, p: Any, book: SourceBook,
                       counters: dict[str, int], step: int,
                       t0: float | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    from agentsearch.agent.listing import ListingQuery
    from agentsearch.sourceinfo import KIND_LABELS

    run_id = ctx["run_id"]
    q = ListingQuery(title_terms=inp.title_terms, source=inp.source, modified_after=inp.modified_after,
                     modified_before=inp.modified_before, doc_type=inp.type, connector_ids=ctx.get("connector_ids"))
    total, docs = await d.list_documents(p, q)
    counters["sources_considered"] += len(docs)
    shown: list[dict[str, Any]] = []
    omitted = 0
    for doc in docs:
        meta = {"modified": doc.modified.isoformat() if doc.modified else None,
                "source_label": KIND_LABELS.get(doc.connector_kind, doc.connector_kind)}
        s, new = book.add_listed(doc.doc_id, doc.doc_version, doc.title, doc.uri, meta)
        if s is None:
            omitted += 1
            continue
        shown.append({**meta, **s})
        if new:
            await d.emit(run_id, "source", {**{k: s[k] for k in _SOURCE_EVENT_KEYS}, "listed": True})
    note = (f"{omitted} more document(s) not listed: this run's limit of {book.max_listed} listed documents is "
            f"reached." if omitted else "")
    sids = [s["sid"] for s in shown]
    result = {"type": "tool_result", "tool_use_id": tuid, "content": format_listing(shown, total, note)}
    ms = _ms(t0) if t0 is not None else None
    await d.emit(run_id, "tool_result", {"id": tuid, "name": "list_documents", "sids": sids, "total": total,
                                         "n_results": len(sids), "omitted": omitted, "step": step,
                                         "duration_ms": ms})
    await _progress(d, run_id, book, counters, step)
    return result, {"sids": sids, "omitted": omitted, "total": total, "duration_ms": ms}


def facts_excerpt(rec: Any, doc_id: str) -> str:
    """The verified values of one document and their quotes: what the model may cite this source for."""
    doc = next((d for d in rec.docs if d.doc_id == doc_id), rec.docs[0])
    vals, quotes = [], []
    for f, vs in doc.values.items():
        if f.startswith("__") or f == "counterparty_role":
            continue
        for v in vs[:2]:
            vals.append(f"{f}: {v.display}")
            if v.quote and v.quote not in quotes:
                quotes.append(v.quote)
    text = "Extracted: " + "; ".join(dict.fromkeys(vals))
    if quotes:
        text += "\nQuotes: " + " | ".join(f'"{q}"' for q in quotes[:8])
    return text[:1200]


async def _run_query(d: ToolDeps, ctx: dict[str, Any], tuid: str, inp: Any, p: Any, book: SourceBook,
                     counters: dict[str, int], step: int, t0: float) -> tuple[dict[str, Any], dict[str, Any]]:
    from agentsearch.facts import consistency
    from agentsearch.facts.query import format_result

    run_id = ctx["run_id"]
    res = await d.query_documents(p, inp, ctx.get("connector_ids"))
    sid_of: dict[str, str] = {}
    omitted = 0
    for rec in res.records:  # every record behind the count gets a source number (the count gate needs them)
        for doc in rec.docs:
            if doc.doc_id in sid_of:
                continue
            s, new = book.add_facts(doc.doc_id, doc.version, doc.title, doc.uri, facts_excerpt(rec, doc.doc_id))
            if s is None:
                omitted += 1
                continue
            sid_of[doc.doc_id] = s["sid"]
            if new:
                await d.emit(run_id, "source", {**{k: s[k] for k in _SOURCE_EVENT_KEYS}, "listed": True,
                                                "facts": True})
    counters["sources_considered"] += len(sid_of)
    lg = consistency.ledger(res, sid_of)
    text = format_result(res, sid_of, inp.limit)
    listed = 0 if (inp.aggregate == "count" and not inp.group_by) else inp.limit
    rest = [s for r in lg["record_sids"][listed:] for s in r[:1]]
    if rest:  # every record behind the count is citable, also when the rows above are capped or not shown
        text += f"\n{'Other records' if listed else 'Records'} behind the count: " + " ".join(f"[{s}]" for s in rest)
    if omitted:
        text += (f"\n{omitted} matching document(s) have no source number: this run's limit of {book.max_listed} "
                 f"listed documents is reached.")
    text += "\n" + consistency.gate_text(lg)
    if lg["ok"] and lg["count"]:
        from agentsearch.agent.prompts import query_done_hint
        text += query_done_hint(ctx.get("tier", ""))
    if lg["record_sids"]:  # the ledger rides on the lowest backing source; finalize's answer check reads it
        first = min((s for r in lg["record_sids"] for s in r), key=lambda x: int(x[1:]))
        src = next(s for s in book.sources if s["sid"] == first)
        src.setdefault("fact_ledgers", []).append(lg)
    sids = sorted(set(sid_of.values()), key=lambda x: int(x[1:]))
    result = {"type": "tool_result", "tool_use_id": tuid, "content": text}
    ms = _ms(t0)
    cov = {k: v for k, v in res.coverage.items() if isinstance(v, (int, float, str))}
    await d.emit(run_id, "tool_result", {"id": tuid, "name": "query_documents", "sids": sids, "total": res.total,
                                         "n_results": len(sids), "omitted": omitted, "step": step,
                                         "duration_ms": ms, "coverage": cov, "count_check": lg["ok"]})
    await _progress(d, run_id, book, counters, step)
    return result, {"sids": sids, "omitted": omitted, "total": res.total, "count_check": lg["ok"],
                    "duration_ms": ms}
