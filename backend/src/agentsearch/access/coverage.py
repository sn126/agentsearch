"""Coverage for the admin console: documents per source and type, fact extraction status, index status. Counts and
titles only (permission `coverage.read`)."""
from __future__ import annotations

from typing import Any
from uuid import UUID

from psycopg import AsyncConnection

SAMPLES = 20
STATUSES = ("ok", "pending", "failed", "skipped", "unclassified", "missing")


async def coverage(conn: AsyncConnection, tenant_id: UUID | str) -> dict[str, Any]:
    t = str(tenant_id)
    per = await (await conn.execute(
        """SELECT d.connector_id, c.name, c.kind, coalesce(k.doc_type, '(none)') AS doc_type, count(*) AS n
             FROM document d JOIN connector c ON c.id = d.connector_id
             LEFT JOIN doc_card k ON k.tenant_id = d.tenant_id AND k.doc_id = d.id
            WHERE NOT d.deleted AND c.status <> 'deleted'
            GROUP BY 1, 2, 3, 4 ORDER BY 2, 4""")).fetchall()
    connectors: dict[Any, dict] = {}
    for r in per:
        c = connectors.setdefault(r["connector_id"], {"id": r["connector_id"], "name": r["name"], "kind": r["kind"],
                                                      "documents": 0, "by_type": {}})
        c["documents"] += r["n"]
        c["by_type"][r["doc_type"]] = r["n"]
    for c in await (await conn.execute(  # connectors with nothing indexed yet still show
            "SELECT id, name, kind FROM connector WHERE status <> 'deleted' ORDER BY created_at")).fetchall():
        connectors.setdefault(c["id"], {"id": c["id"], "name": c["name"], "kind": c["kind"], "documents": 0,
                                        "by_type": {}})
    st = await (await conn.execute(
        """SELECT coalesce(k.doc_type, '(none)') AS doc_type,
                  coalesce(k.status, 'missing') AS status, count(*) AS n,
                  count(*) FILTER (WHERE k.doc_version <> d.version) AS stale
             FROM document d LEFT JOIN doc_card k ON k.tenant_id = d.tenant_id AND k.doc_id = d.id
            WHERE NOT d.deleted GROUP BY 1, 2""")).fetchall()
    types: dict[str, dict] = {}
    for r in st:
        row = types.setdefault(r["doc_type"], {"doc_type": r["doc_type"], "documents": 0, "stale": 0,
                                               **{s: 0 for s in STATUSES}})
        row["documents"] += r["n"]
        row["stale"] += r["stale"]
        row[r["status"] if r["status"] in STATUSES else "unclassified"] += r["n"]
    facts = await (await conn.execute(
        """SELECT count(*) AS total, count(*) FILTER (WHERE f.verified) AS verified,
                  count(*) FILTER (WHERE NOT f.verified) AS unverified,
                  count(*) FILTER (WHERE f.extra ? 'disputed') AS disputed
             FROM fact f JOIN document d ON d.tenant_id = f.tenant_id AND d.id = f.doc_id
                                        AND d.version = f.doc_version AND NOT d.deleted""")).fetchone()
    failed = await (await conn.execute(
        """SELECT k.doc_id, d.title, k.doc_type, k.error, k.updated_at FROM doc_card k
             JOIN document d ON d.tenant_id = k.tenant_id AND d.id = k.doc_id AND NOT d.deleted
            WHERE k.status = 'failed' ORDER BY k.updated_at DESC LIMIT %s""", (SAMPLES,))).fetchall()
    unverified = await (await conn.execute(
        """SELECT f.doc_id, d.title, f.field, f.reason FROM fact f
             JOIN document d ON d.tenant_id = f.tenant_id AND d.id = f.doc_id AND d.version = f.doc_version
                            AND NOT d.deleted
            WHERE NOT f.verified ORDER BY f.id DESC LIMIT %s""", (SAMPLES,))).fetchall()
    idx = await (await conn.execute(
        """SELECT (SELECT count(DISTINCT doc_id) FROM outbox WHERE tenant_id = %(t)s AND processed_at IS NULL)
                    AS reindex_pending,
                  (SELECT count(*) FROM document d LEFT JOIN index_state i ON i.tenant_id = d.tenant_id
                                                                         AND i.doc_id = d.id
                    WHERE d.tenant_id = %(t)s AND NOT d.deleted
                      AND i.indexed_version IS DISTINCT FROM d.version) AS stale,
                  (SELECT max(indexed_at) FROM index_state WHERE tenant_id = %(t)s) AS last_indexed_at""",
        {"t": t})).fetchone()
    from agentsearch import index
    try:
        desc = await index.describe()
    except Exception as e:
        desc = {"error": str(e)[:200]}
    return {"documents": sum(c["documents"] for c in connectors.values()),
            "connectors": list(connectors.values()),
            "types": sorted(types.values(), key=lambda r: (-r["documents"], r["doc_type"])),
            "facts": dict(facts), "failed": failed, "unverified_samples": unverified,
            "index": {"backend": desc.get("backend"), "lexical": desc.get("lexical"),
                      "writers": desc.get("writers") or [], "error": desc.get("error"), **dict(idx)}}
