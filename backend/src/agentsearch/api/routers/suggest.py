"""Autocomplete for the question and search boxes: GET /v1/suggest?q=.

Three kinds, merged in this order and deduplicated:
- `query`: the caller's own recent chat questions that start with the typed text (newest first);
- `title`: titles of documents the caller can read that contain every typed word (title start, then word start,
  then anywhere; shorter and newer first);
- `phrase`: completions of the word being typed, taken from those same visible titles (e.g. "brack" ->
  "Brackenfield Health Systems"), ranked by how many visible documents carry them.

Permissions: titles and phrases come only from documents that pass the acl_set visibility predicate
(acl.visible_clause: allow ∩ P ≠ ∅ and deny ∩ P = ∅, deny wins) on the caller's principal set, under the tenant's
RLS, and never from deleted documents. Recent questions are the caller's own. Other users' questions are never
suggested (they could reveal what others asked about). Nothing here reads document bodies.
"""
import re
import time
from collections import Counter, defaultdict
from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel

from agentsearch import db
from agentsearch.acl import visible_clause
from agentsearch.api import models as m
from agentsearch.auth import require_scope
from agentsearch.sourceinfo import label, web_url
from agentsearch.types import Principal

router = APIRouter(tags=["search"], responses=m.errors(401, 403, 422))

MAX_Q = 100
TITLE_POOL = 300  # visible titles fetched per request: the title suggestions and the phrase counts come from them
RECENT_POOL = 500  # the caller's most recent chat questions scanned for prefix matches
CONTINUE_PREFIX = "Continue: read the documents"
_WORD = re.compile(r"[^\W_]+(?:['’.&-][^\W_]+)*", re.UNICODE)
_EXT = re.compile(r"\.(?:pdf|docx?|md|markdown|txt|rtf|odt|xlsx?|csv|ods|pptx?|odp|html?)$", re.I)
_EDGE_STOP = {"a", "an", "the", "of", "and", "or", "for", "to", "in", "on", "at", "by", "with", "from", "vs", "v"}


class Suggestion(BaseModel):
    kind: str  # query | title | phrase
    text: str
    doc_id: str | None = None
    label: str | None = None
    source_kind: str | None = None
    external_url: str | None = None


class SuggestOut(BaseModel):
    suggestions: list[Suggestion]
    took_ms: float


def _like(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def normalize(q: str) -> str:
    return " ".join((q or "").split())[:MAX_Q]


def title_sql(p: Principal, words: list[str], limit: int = TITLE_POOL) -> tuple[str, list[Any]]:
    """Visible, non-deleted documents whose lower-cased title contains every word. Pure (unit-tested)."""
    phrase = " ".join(words)
    params: list[Any] = [f"{_like(phrase)}%", r"(^|[^[:alnum:]])" + re.escape(phrase), sorted(p.principals)]
    where = ["NOT d.deleted", visible_clause("d")]
    for w in words:
        where.append("lower(d.title) LIKE %s")
        params.append(f"%{_like(w)}%")
    sql = ("SELECT d.id, d.title, d.uri, c.kind AS connector_kind, "
           "CASE WHEN lower(d.title) LIKE %s THEN 0 WHEN lower(d.title) ~ %s THEN 1 ELSE 2 END AS rank "
           "FROM document d JOIN connector c ON c.id = d.connector_id AND c.tenant_id = d.tenant_id "
           f"WHERE {' AND '.join(where)} "
           "ORDER BY rank, length(d.title), COALESCE(d.source_updated_at, d.updated_at) DESC, d.id LIMIT %s")
    params.append(limit)
    return sql, params


def clean_title(t: str) -> str:
    return " ".join(_EXT.sub("", (t or "").replace("_", " ")).split())


def phrases(titles: list[tuple[str, str]], q: str, limit: int = 3) -> list[str]:
    """Completions of the word being typed from visible titles: [(doc_id, title)] -> phrases, most documents
    first. A phrase is the typed words (the last one completed) plus up to two following title words; longer
    phrases need two documents. Pure (unit-tested)."""
    qw = [w.lower() for w in _WORD.findall(q)]
    if not qw:
        return []
    n = len(qw)
    docs: dict[str, set[str]] = defaultdict(set)
    forms: dict[str, Counter] = defaultdict(Counter)
    for doc_id, title in titles:
        toks = _WORD.findall(clean_title(title))
        low = [t.lower() for t in toks]
        for i in range(len(toks) - n + 1):
            if low[i:i + n - 1] != qw[:-1] or not low[i + n - 1].startswith(qw[-1]):
                continue
            for j in range(i + n, min(i + n + 3, len(toks) + 1)):
                if low[j - 1] in _EDGE_STOP:
                    continue
                text = " ".join(toks[i:j])
                key = text.lower()
                docs[key].add(doc_id)
                forms[key][text] += 1
    typed = " ".join(qw)
    cands = []
    for key, ds in docs.items():
        if key == typed:
            continue  # nothing left to complete
        extra = len(key.split()) - n
        if extra > 0 and len(ds) < 2:
            continue
        cands.append((len(ds), extra, forms[key].most_common(1)[0][0]))
    cands.sort(key=lambda c: (-c[0], -c[1], c[2].lower()))
    out: list[str] = []
    for count, _extra, text in cands:
        # a shorter phrase carried by exactly the same documents as a longer one already picked adds nothing
        if any(o.lower().startswith(text.lower() + " ") and len(docs[o.lower()]) == count for o in out):
            continue
        out.append(text)
        if len(out) >= limit:
            break
    return out


def merge(queries: list[str], titles: list[dict[str, Any]], phr: list[str], limit: int) -> list[dict[str, Any]]:
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for s in ([{"kind": "query", "text": t} for t in queries[:3]] + titles[:5]
              + [{"kind": "phrase", "text": t} for t in phr[:3]]):
        k = s["text"].lower()
        if k in seen:
            continue
        seen.add(k)
        out.append(s)
    return out[:limit]


async def recent_queries(conn, p: Principal, q: str, n: int) -> list[str]:
    rows = await (await conn.execute(
        """SELECT msg, max(created_at) AS at FROM (
               SELECT input->>'message' AS msg, created_at FROM run
                WHERE tenant_id = %s AND user_id = %s AND kind = 'chat'
                ORDER BY created_at DESC LIMIT %s) r
            WHERE msg IS NOT NULL AND lower(msg) LIKE %s AND msg NOT LIKE %s
            GROUP BY msg ORDER BY at DESC LIMIT %s""",
        (p.tenant_id, p.user_id, RECENT_POOL, f"{_like(q.lower())}%", f"{_like(CONTINUE_PREFIX)}%", n * 3))).fetchall()
    out, seen = [], set()
    for r in rows:
        t = " ".join(r["msg"].split())
        if t.lower() not in seen and t.lower() != q.lower():
            seen.add(t.lower())
            out.append(t[:200])
    return out[:n]


@router.get("/v1/suggest", response_model=SuggestOut)
async def suggest(q: str = Query("", max_length=500), limit: int = Query(8, ge=1, le=15),
                  p: Principal = Depends(require_scope("chat", "search"))):
    t0 = time.perf_counter()
    text = normalize(q)
    words = [w.lower() for w in _WORD.findall(text)]
    titles: list[dict[str, Any]] = []
    phr: list[str] = []
    async with db.tenant_conn(p.tenant_id) as conn:
        queries = await recent_queries(conn, p, text, 5 if not words else 3)
        if words and p.principals and len(text) >= 2:
            sql, params = title_sql(p, words)
            rows = await (await conn.execute(sql, params)).fetchall()
            for r in rows[:5]:
                titles.append({"kind": "title", "text": clean_title(r["title"]) or r["title"], "doc_id": r["id"],
                               "label": label(r["connector_kind"], r["title"], r["id"]),
                               "source_kind": r["connector_kind"],
                               "external_url": web_url(r["uri"]) if r["connector_kind"] != "files" else None})
            phr = phrases([(r["id"], r["title"]) for r in rows], text)
    out = merge(queries, titles, phr, limit) if words else [{"kind": "query", "text": t} for t in queries][:limit]
    return {"suggestions": out, "took_ms": round((time.perf_counter() - t0) * 1000, 2)}
