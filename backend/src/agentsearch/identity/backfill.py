"""`agentsearch acl-backfill`: bring existing data onto the identity graph and acl_set.

Migrations 0030/0031 already run the same SQL once. The command is the idempotent repair/verify path an
operator runs after upgrading (and any time later):
  1. accounts and flat group_membership rows -> principals and 'local' edges; closure rebuilt from the edges;
  2. every document's acl_set_id recomputed from document_acl (a changed row re-enqueues the document);
  3. documents whose index projection does not carry their current acl_set (index_state.acl_hash differs from
     the set's content hash) are enqueued for the projector, so OpenSearch filters on set ids;
  4. optionally (--gc) acl_sets no document references are deleted;
  5. a report: counts, documents without a set, and unresolved principals (ACL keys nobody answers to).
--dry-run reports what would change and rolls back.
"""
from __future__ import annotations

from agentsearch import db, identity

EMPTY_HASH = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"  # sha256(b"")


class _Rollback(Exception):
    pass


async def backfill(tenant: str | None = None, gc: bool = False, dry_run: bool = False) -> list[dict]:
    out: list[dict] = []
    async with db.system_conn() as conn:
        rows = await (await conn.execute(
            "SELECT id, name FROM tenant WHERE (%s::text IS NULL OR name = %s) ORDER BY name",
            (tenant, tenant))).fetchall()
    if tenant and not rows:
        raise SystemExit(f"no workspace named {tenant!r}")
    for t in rows:
        rep: dict = {"tenant": t["name"]}
        try:
            async with db.system_conn() as conn:
                rep["closure_rows"] = (await (await conn.execute(
                    "SELECT identity_backfill_tenant(%s) AS n", (t["id"],))).fetchone())["n"]
                rep["documents_reassigned"] = (await (await conn.execute(
                    "SELECT acl_backfill_tenant(%s) AS n", (t["id"],))).fetchone())["n"]
                await conn.execute("SET CONSTRAINTS ALL IMMEDIATE")
                cur = await conn.execute(
                    """INSERT INTO outbox (tenant_id, doc_id)
                       SELECT d.tenant_id, d.id FROM document d
                         LEFT JOIN acl_set s ON s.id = d.acl_set_id
                         LEFT JOIN index_state i ON i.tenant_id = d.tenant_id AND i.doc_id = d.id
                        WHERE d.tenant_id = %s AND NOT d.deleted
                          AND i.acl_hash IS DISTINCT FROM coalesce(s.hash, %s)
                          AND NOT EXISTS (SELECT 1 FROM outbox o WHERE o.tenant_id = d.tenant_id
                                          AND o.doc_id = d.id AND o.processed_at IS NULL)""",
                    (t["id"], EMPTY_HASH))
                rep["reindex_enqueued"] = cur.rowcount  # stale projections not already queued by a set change
                if cur.rowcount:
                    await conn.execute("SELECT pg_notify('outbox', '')")
                rep["reindex_pending"] = (await (await conn.execute(
                    "SELECT count(DISTINCT doc_id) AS n FROM outbox WHERE tenant_id = %s AND processed_at IS NULL",
                    (t["id"],))).fetchone())["n"]
                rep["acl_sets_removed"] = (await (await conn.execute(
                    "SELECT acl_set_gc(%s) AS n", (t["id"],))).fetchone())["n"] if gc else 0
                c = await (await conn.execute(
                    """SELECT (SELECT count(*) FROM document WHERE tenant_id = %(t)s AND NOT deleted) AS documents,
                              (SELECT count(*) FROM document WHERE tenant_id = %(t)s AND NOT deleted
                                 AND acl_set_id IS NULL) AS documents_without_acl,
                              (SELECT count(*) FROM acl_set WHERE tenant_id = %(t)s) AS acl_sets,
                              (SELECT count(*) FROM principal WHERE tenant_id = %(t)s AND kind = 'user') AS users,
                              (SELECT count(*) FROM principal WHERE tenant_id = %(t)s AND kind = 'group') AS groups,
                              (SELECT count(*) FROM principal WHERE tenant_id = %(t)s AND kind = 'external')
                                 AS external,
                              (SELECT count(*) FROM principal_membership WHERE tenant_id = %(t)s) AS edges""",
                    {"t": t["id"]})).fetchone()
                rep.update(c)
                unresolved = await identity.unresolved_keys(conn, t["id"])
                rep["unresolved_principals"] = len(unresolved)
                rep["unresolved_top"] = [f"{u['key']} ({u['effect']}, {u['docs']} docs)" for u in unresolved[:10]]
                if dry_run:
                    rep["dry_run"] = True
                    raise _Rollback()
        except _Rollback:
            pass
        out.append(rep)
    return out
