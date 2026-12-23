"""`list_documents` for the agent: enumerate every document the user may read by title.

Search ranks and truncates (8 results a call), so "list all / how many ever" questions miss documents whose text
ranks low. Listing is a metadata query over Postgres instead: no bodies, no ranking, every permitted match up to
LIST_CAP, plus the exact total.

Permissions match search and `acl.readable_docs`: the run's principal set (recomputed per tool call), deleted
documents excluded, and the query runs on a tenant connection, so RLS confines it to the tenant.
"""
import re
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from agentsearch.acl import visible_clause
from agentsearch.types import Principal

LIST_CAP = 200
MAX_TERMS = 10
# document "type" has no column: inferred from the source link and the file extension in the title or path
TYPE_PATTERNS: dict[str, list[str]] = {
    "document": ["%docs.google.com/document/%", "%.docx", "%.doc", "%.md", "%.txt", "%.html", "%.rtf", "%.odt"],
    "spreadsheet": ["%docs.google.com/spreadsheets/%", "%.xlsx", "%.xls", "%.csv", "%.ods"],
    "presentation": ["%docs.google.com/presentation/%", "%.pptx", "%.ppt", "%.odp"],
    "pdf": ["%.pdf"],
}
SOURCE_ALIASES = {"drive": "gdrive", "google drive": "gdrive", "google": "gdrive", "gdrive": "gdrive",
                  "files": "files", "file": "files", "folder": "files", "sharepoint": "sharepoint",
                  "onedrive": "sharepoint", "smb": "smb", "file share": "smb"}
_WORD = re.compile(r"[^\W_]+", re.UNICODE)


def stem(word: str) -> str:
    """Light, prefix-safe stemming: the result is matched as a substring, so 'invoices' -> 'invoice' matches both
    'Invoice' and 'Invoices', and 'companies' -> 'compan' matches 'company'."""
    w = word.lower()
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3]
    if len(w) > 4 and w.endswith(("sses", "xes", "zes", "ches", "shes")):
        return w[:-2]
    if len(w) > 5 and w.endswith("ing"):
        return w[:-3]
    if len(w) > 4 and w.endswith("ed") and not w.endswith("eed"):
        return w[:-2]
    if len(w) > 3 and w.endswith("s") and not w.endswith(("ss", "us", "is")):
        return w[:-1]
    return w


def term_groups(terms: list[str]) -> list[list[str]]:
    """Each term (a word or short phrase) -> its stemmed words. Terms are OR'ed; words of one term are AND'ed,
    in any order and across separators, so 'sales agreement' matches 'Pilot_Sales_Agreement_X'."""
    out: list[list[str]] = []
    for t in terms[:MAX_TERMS]:
        words = [stem(w) for w in _WORD.findall(t or "")]
        words = [w for w in words if w]
        if words and words not in out:
            out.append(words)
    return out


def _like(s: str) -> str:
    return "%" + s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _as_date(v: Any) -> date | None:
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    return date.fromisoformat(str(v)[:10])


@dataclass
class ListingQuery:
    title_terms: list[str]
    source: str | None = None
    modified_after: date | None = None
    modified_before: date | None = None
    doc_type: str | None = None
    connector_ids: list[str] | None = None  # the run's connector scope (None = all)
    cap: int = LIST_CAP


def build_sql(p: Principal, q: ListingQuery) -> tuple[str, list[Any]]:
    """-> (sql, params). Pure, so the permission and filter clauses are unit-testable without a database."""
    # files connector: the title may be a markdown heading, so match the path (source_id) too; Drive source ids
    # are opaque file ids and are not matched
    hay = "(d.title || ' ' || CASE WHEN c.kind = 'files' THEN d.source_id ELSE '' END)"
    where = ["NOT d.deleted", visible_clause("d")]
    params: list[Any] = [sorted(p.principals)]
    if q.connector_ids is not None:
        where.append("d.connector_id::text = ANY(%s)")
        params.append([str(c) for c in q.connector_ids])
    groups = term_groups(q.title_terms)
    if groups:
        ors = []
        for words in groups:
            ors.append("(" + " AND ".join(f"{hay} ILIKE %s" for _ in words) + ")")
            params.extend(_like(w) for w in words)
        where.append("(" + " OR ".join(ors) + ")")
    if q.source:
        s = q.source.strip().lower()
        where.append("(c.kind = %s OR lower(c.name) = %s OR c.id::text = %s)")
        params.extend([SOURCE_ALIASES.get(s, s), s, s])
    modified = "COALESCE(d.source_updated_at, d.updated_at)"
    if q.modified_after:
        where.append(f"{modified} >= %s")
        params.append(q.modified_after)
    if q.modified_before:
        where.append(f"{modified} < (%s::date + 1)")  # inclusive of the whole day
        params.append(q.modified_before)
    if q.doc_type:
        pats = TYPE_PATTERNS[q.doc_type]
        where.append("(" + " OR ".join("(d.uri ILIKE %s OR d.title ILIKE %s OR d.source_id ILIKE %s)"
                                       for _ in pats) + ")")
        for pat in pats:
            params.extend([pat, pat, pat])
    sql = (f"SELECT d.id, d.version, d.title, d.uri, {modified} AS modified, c.kind AS connector_kind, "
           f"c.name AS connector_name, count(*) OVER () AS total "
           f"FROM document d JOIN connector c ON c.id = d.connector_id AND c.tenant_id = d.tenant_id "
           f"WHERE {' AND '.join(where)} ORDER BY {modified} DESC, d.title, d.id LIMIT %s")
    params.append(max(1, min(int(q.cap), LIST_CAP)))
    return sql, params


@dataclass
class ListedDoc:
    doc_id: str
    doc_version: int
    title: str
    uri: str | None
    modified: date | None
    connector_kind: str
    connector_name: str


async def list_documents(p: Principal, q: ListingQuery) -> tuple[int, list[ListedDoc]]:
    """-> (total matches, the newest `cap` of them). Runs on the tenant's RLS connection as principal p."""
    from agentsearch import db

    sql, params = build_sql(p, q)
    async with db.tenant_conn(p.tenant_id) as conn:
        rows = await (await conn.execute(sql, params)).fetchall()
    total = int(rows[0]["total"]) if rows else 0
    return total, [ListedDoc(doc_id=r["id"], doc_version=int(r["version"]), title=r["title"] or "", uri=r["uri"],
                             modified=_as_date(r["modified"]), connector_kind=r["connector_kind"],
                             connector_name=r["connector_name"]) for r in rows]
