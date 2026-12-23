"""Fact-layer storage (migration 0040): doc_card, fact, entity_alias, fact_settings.

One card per document (its latest extracted version); the facts of a card are replaced together in one
transaction. Readers (query.py) only use a card whose `doc_version` equals the document's current version, so a
new version is "pending" until re-extracted and a stale fact is never served. Deleting a document removes nothing
here by itself (readers skip deleted documents); `purge_document` erases a document's derived rows for the
purge registry (`PURGE_TABLES`).
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from agentsearch.facts import normalize as N
from agentsearch.facts.schemas import FieldValue

# Derived stores keyed by document id, for the erasure pipeline's purge registry. entity_alias holds
# names, not document ids: purge_document drops the names no remaining fact uses.
PURGE_TABLES: tuple[tuple[str, str], ...] = (("fact", "doc_id"), ("doc_card", "doc_id"))


def purge_tables() -> list[tuple[str, str]]:
    """(table, document-id column) of every fact-layer table keyed by document id."""
    return list(PURGE_TABLES)


def text_hash(text: str) -> str:
    return hashlib.sha256((text or "").encode()).hexdigest()


def to_rows(facts: list[FieldValue]) -> list[dict[str, Any]]:
    """FieldValues -> fact rows (also the in-memory rows the eval feeds to query.run)."""
    out = []
    ordinals: dict[str, int] = {}
    for f in facts:
        o = ordinals.get(f.field, 0)
        ordinals[f.field] = o + 1
        row: dict[str, Any] = {"field": f.field, "kind": f.kind, "ordinal": o, "value_text": None,
                               "value_num": None, "value_date": None, "currency": None, "qualifier": f.qualifier,
                               "quote": (f.quote or "")[:2000], "verified": bool(f.verified),
                               "extractor": f.extractor, "confidence": float(f.confidence or 0),
                               "reason": f.reason or None, "span_start": f.span[0] if f.span else None,
                               "span_end": f.span[1] if f.span else None,
                               "extra": {k: v for k, v in f.extra.items() if v is not None}}
        if f.kind == "money":
            m = N.to_money(f.value)
            if m:
                row["value_num"], row["currency"] = m
                row["value_text"] = f"{m[1]} {m[0]}"
            else:
                row["value_text"] = str(f.value)
        elif f.kind == "int":
            try:
                row["value_num"] = int(f.value)
                row["value_text"] = str(int(f.value))
            except (TypeError, ValueError):
                row["value_text"] = str(f.value)
        elif f.kind == "date":
            d = N.to_date(f.value)
            row["value_date"] = d
            row["value_text"] = d.isoformat() if d else str(f.value)
        else:
            row["value_text"] = str(f.value)
        out.append(row)
    return out


_COLS = ("field", "kind", "ordinal", "value_text", "value_num", "value_date", "currency", "qualifier", "quote",
         "verified", "extractor", "confidence", "reason", "span_start", "span_end", "extra")


async def save(conn, tenant_id: str, doc_id: str, version: int, *, doc_type: str, type_confidence: str,
               classifier: str, status: str, extractor: str, pipeline: str, thash: str, facts: list[FieldValue],
               error: str | None = None, stats: dict[str, Any] | None = None) -> bool:
    """Replace the document's card and facts, unless the document moved past `version` (then the newer task
    writes). -> True if written."""
    cur = await (await conn.execute("SELECT version, deleted FROM document WHERE id = %s FOR SHARE",
                                    (doc_id,))).fetchone()
    if cur is None or cur["version"] != version:
        return False
    await conn.execute("DELETE FROM fact WHERE doc_id = %s", (doc_id,))
    await conn.execute(
        """INSERT INTO doc_card (tenant_id, doc_id, doc_version, doc_type, type_confidence, classifier, status,
                                 extractor, pipeline, text_hash, error, stats, updated_at)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, now())
           ON CONFLICT (tenant_id, doc_id) DO UPDATE SET doc_version = EXCLUDED.doc_version,
             doc_type = EXCLUDED.doc_type, type_confidence = EXCLUDED.type_confidence,
             classifier = EXCLUDED.classifier, status = EXCLUDED.status, extractor = EXCLUDED.extractor,
             pipeline = EXCLUDED.pipeline, text_hash = EXCLUDED.text_hash, error = EXCLUDED.error,
             stats = EXCLUDED.stats, updated_at = now()""",
        (tenant_id, doc_id, version, doc_type, type_confidence, classifier, status, extractor, pipeline, thash,
         error, json.dumps(stats or {})))
    rows = to_rows(facts)
    if rows:
        async with conn.cursor() as c:
            await c.executemany(
                f"INSERT INTO fact (tenant_id, doc_id, doc_version, doc_type, {', '.join(_COLS)}) "
                f"VALUES (%s, %s, %s, %s, {', '.join(['%s'] * (len(_COLS) - 1))}, %s::jsonb)",
                [(tenant_id, doc_id, version, doc_type, *[r[k] for k in _COLS[:-1]], json.dumps(r["extra"],
                                                                                               default=str))
                 for r in rows])
    return True


async def carry_forward(conn, doc_id: str, version: int, thash: str) -> bool:
    """A new version with unchanged text (an ACL or title change bumps the version): move the card and facts to
    it without re-extracting. -> True if the stored card had the same text."""
    row = await (await conn.execute("SELECT doc_version, text_hash, status FROM doc_card WHERE doc_id = %s",
                                    (doc_id,))).fetchone()
    if row is None or row["text_hash"] != thash or row["doc_version"] >= version or row["status"] == "failed":
        return False
    await conn.execute("UPDATE doc_card SET doc_version = %s, updated_at = now() WHERE doc_id = %s",
                       (version, doc_id))
    await conn.execute("UPDATE fact SET doc_version = %s WHERE doc_id = %s", (version, doc_id))
    return True


async def mark(conn, tenant_id: str, doc_id: str, version: int, status: str, error: str | None = None) -> None:
    """Record a pending or failed card for this version without touching stored facts of older versions."""
    await conn.execute(
        """INSERT INTO doc_card (tenant_id, doc_id, doc_version, doc_type, status, error, updated_at)
           VALUES (%s, %s, %s, 'other', %s, %s, now())
           ON CONFLICT (tenant_id, doc_id) DO UPDATE SET status = EXCLUDED.status, error = EXCLUDED.error,
             doc_version = EXCLUDED.doc_version, updated_at = now()
           WHERE doc_card.doc_version <= EXCLUDED.doc_version""",
        (tenant_id, doc_id, version, status, error))


async def settings_of(conn, tenant_id: str) -> dict[str, Any]:
    row = await (await conn.execute(
        """SELECT s.self_names, s.policy, t.verified_domains
             FROM tenant t LEFT JOIN fact_settings s ON s.tenant_id = t.id WHERE t.id = %s""",
        (tenant_id,))).fetchone()
    if row is None:
        return {"self_names": [], "policy": None, "domains": []}
    return {"self_names": list(row["self_names"] or []), "policy": row["policy"],
            "domains": list(row["verified_domains"] or [])}


async def rebuild_aliases(conn, tenant_id: str) -> int:
    """Recompute entity_alias for the tenant from every party name in its facts (content-independent rule
    clusters; resolve.py). Runs on the tenant connection; -> number of names."""
    from agentsearch.facts import resolve

    rows = await (await conn.execute(
        "SELECT DISTINCT value_text AS n FROM fact WHERE kind = 'party' AND value_text IS NOT NULL "
        "UNION SELECT DISTINCT qualifier FROM fact WHERE field = 'signature' AND qualifier IS NOT NULL")).fetchall()
    names = [r["n"] for r in rows if r["n"]]
    cl = resolve.clusters(names)
    await conn.execute("DELETE FROM entity_alias WHERE tenant_id = %s", (tenant_id,))
    if cl:
        async with conn.cursor() as c:
            await c.executemany(
                "INSERT INTO entity_alias (tenant_id, kind, norm, alias, cluster) VALUES (%s, 'org', %s, %s, %s) "
                "ON CONFLICT DO NOTHING",
                [(tenant_id, N.name_norm(n), n, c_) for n, c_ in sorted(cl.items())])
    return len(cl)


async def purge_document(conn, tenant_id: str, doc_id: str) -> dict[str, int]:
    """Erase a document's derived fact-layer rows (the purge registry calls this or deletes PURGE_TABLES rows
    itself), then drop alias names no remaining fact carries. Tenant connection."""
    n_fact = (await conn.execute("DELETE FROM fact WHERE doc_id = %s", (doc_id,))).rowcount
    n_card = (await conn.execute("DELETE FROM doc_card WHERE doc_id = %s", (doc_id,))).rowcount
    n_alias = (await conn.execute(
        """DELETE FROM entity_alias a WHERE a.tenant_id = %s AND NOT EXISTS (
             SELECT 1 FROM fact f WHERE f.tenant_id = a.tenant_id AND (f.value_text = a.alias OR f.qualifier = a.alias))""",
        (tenant_id,))).rowcount
    return {"fact": n_fact, "doc_card": n_card, "entity_alias": n_alias}
