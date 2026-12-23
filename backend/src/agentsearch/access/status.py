"""Per-connector permission status: how many documents carry an ACL, which principals the ACLs name and whether the
identity graph knows them (an unresolved principal grants nothing until a directory or sign-in creates it), broad
sharing, and when the ACLs were last refreshed (every completed sync re-reads them)."""
from __future__ import annotations

from typing import Any
from uuid import UUID

from psycopg import AsyncConnection

from agentsearch.access import reach as R

UNRESOLVED_SHOWN = 200
_REFS = """
  WITH refs AS (
    SELECT d.connector_id, k.key, k.effect, count(*) AS docs
      FROM document d JOIN acl_set s ON s.id = d.acl_set_id
      CROSS JOIN LATERAL (SELECT unnest(s.allow) AS key, 'allow' AS effect
                          UNION ALL SELECT unnest(s.deny), 'deny') k
     WHERE d.tenant_id = %(t)s AND NOT d.deleted
     GROUP BY d.connector_id, k.key, k.effect),
  named AS (
    SELECT r.*, (r.key LIKE 'user:%%' OR r.key LIKE 'group:%%') AS principal_key,
           (EXISTS (SELECT 1 FROM principal p WHERE p.tenant_id = %(t)s AND p.key = r.key)
            OR EXISTS (SELECT 1 FROM principal_alias a WHERE a.tenant_id = %(t)s AND a.key = r.key)) AS resolved
      FROM refs r)
"""


async def connector_permissions(conn: AsyncConnection, tenant_id: UUID | str) -> dict[str, Any]:
    t = str(tenant_id)
    conns = await (await conn.execute(
        """SELECT c.id, c.name, c.kind, c.status, c.paused,
                  count(d.id) FILTER (WHERE NOT d.deleted) AS documents,
                  count(d.id) FILTER (WHERE NOT d.deleted AND d.acl_set_id IS NULL) AS documents_without_acl
             FROM connector c LEFT JOIN document d ON d.connector_id = c.id
            WHERE c.status <> 'deleted' GROUP BY c.id ORDER BY c.created_at, c.name""")).fetchall()
    refs = await (await conn.execute(
        _REFS + """SELECT connector_id, count(DISTINCT key) FILTER (WHERE principal_key) AS referenced,
                          count(DISTINCT key) FILTER (WHERE principal_key AND resolved) AS resolved,
                          count(DISTINCT key) FILTER (WHERE principal_key AND NOT resolved) AS unresolved
                     FROM named GROUP BY connector_id""", {"t": t})).fetchall()
    unresolved = await (await conn.execute(
        _REFS + """SELECT n.key, n.effect, sum(n.docs)::int AS documents,
                          array_agg(DISTINCT n.connector_id) AS connector_ids
                     FROM named n WHERE n.principal_key AND NOT n.resolved
                    GROUP BY n.key, n.effect ORDER BY sum(n.docs) DESC, n.key""", {"t": t})).fetchall()
    runs = await (await conn.execute(
        """SELECT DISTINCT ON (connector_id) connector_id, status, finished_at, errors FROM sync_run
            ORDER BY connector_id, started_at DESC""")).fetchall()
    done = await (await conn.execute(
        "SELECT connector_id, max(finished_at) AS at FROM sync_run WHERE status = 'completed' "
        "GROUP BY connector_id")).fetchall()
    skips = await (await conn.execute(
        "SELECT connector_id, reason, count(*) AS n FROM connector_skip GROUP BY connector_id, reason")).fetchall()
    # broad sharing per connector: documents whose set carries a broad allow entry
    ix = await R.user_index(conn, tenant_id)
    sets = await (await conn.execute(
        """SELECT d.connector_id, s.id, s.allow, s.deny, count(*) AS docs FROM document d
             JOIN acl_set s ON s.id = d.acl_set_id WHERE NOT d.deleted GROUP BY d.connector_id, s.id""")).fetchall()
    info = await R.principal_info(conn, tenant_id, {k for s in sets for k in s["allow"]})
    broad_docs: dict[Any, int] = {}
    for s in sets:
        if any(R.entry(k, info, ix, "allow")["broad"] for k in s["allow"]):
            broad_docs[s["connector_id"]] = broad_docs.get(s["connector_id"], 0) + s["docs"]
    ref_by = {r["connector_id"]: r for r in refs}
    run_by = {r["connector_id"]: r for r in runs}
    done_by = {r["connector_id"]: r["at"] for r in done}
    skip_by: dict[Any, dict[str, int]] = {}
    for s in skips:
        skip_by.setdefault(s["connector_id"], {})[s["reason"]] = s["n"]
    names = {c["id"]: c["name"] for c in conns}
    out = []
    for c in conns:
        rf, run = ref_by.get(c["id"]) or {}, run_by.get(c["id"])
        errs = (run or {}).get("errors") or []
        first = errs[0].get("error") if errs and isinstance(errs[0], dict) else (str(errs[0]) if errs else None)
        out.append({"id": c["id"], "name": c["name"], "kind": c["kind"], "status": c["status"], "paused": c["paused"],
                    "documents": c["documents"], "documents_without_acl": c["documents_without_acl"],
                    "broad_documents": broad_docs.get(c["id"], 0),
                    "principals_referenced": rf.get("referenced", 0), "principals_resolved": rf.get("resolved", 0),
                    "principals_unresolved": rf.get("unresolved", 0), "last_acl_sync_at": done_by.get(c["id"]),
                    "last_sync_status": run["status"] if run else None,
                    "last_sync_error": first if run and run["status"] == "failed" else None,
                    "skipped_total": sum((skip_by.get(c["id"]) or {}).values()),
                    "skip_reasons": skip_by.get(c["id"]) or {}})
    counts = await (await conn.execute(
        """SELECT count(*) FILTER (WHERE kind = 'user') AS users, count(*) FILTER (WHERE kind = 'group') AS groups,
                  count(*) FILTER (WHERE kind = 'external') AS external,
                  (SELECT count(*) FROM principal_membership) AS memberships,
                  (SELECT coalesce(max(epoch), 0) FROM identity_epoch) AS epoch
             FROM principal""")).fetchone()
    return {"connectors": out,
            "unresolved": [{"key": u["key"], "effect": u["effect"], "documents": u["documents"],
                            "connectors": [{"id": i, "name": names.get(i)} for i in u["connector_ids"]]}
                           for u in unresolved[:UNRESOLVED_SHOWN]],
            "unresolved_total": len({u["key"] for u in unresolved}),
            "identity": dict(counts)}
