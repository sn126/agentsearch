"""Projector: outbox -> chunk index backends (index/base.py). Runs as the system role."""
import asyncio
import hashlib
import logging
from uuid import UUID

import psycopg

from agentsearch import acl, db
from agentsearch import index as chunk_index
from agentsearch.config import settings
from agentsearch.index import monitors
from agentsearch.projector.delivery import deliver_once

log = logging.getLogger("agentsearch.projector")


async def lag_seconds() -> float:
    """now - oldest unprocessed outbox row (0 if the queue is empty). Global, not per tenant."""
    async with db.system_conn() as conn:
        row = await (await conn.execute(
            "SELECT EXTRACT(EPOCH FROM now() - min(created_at)) AS lag FROM outbox "
            "WHERE processed_at IS NULL")).fetchone()
    return float(row["lag"] or 0.0)


async def _plan(conn, tenant_id: UUID, doc_id: str) -> dict:
    """index_state for the document's current state: {"version", "acl_hash"}, or {"delete_all": True}."""
    doc = await (await conn.execute(
        "SELECT version, deleted, acl_set_id FROM document WHERE tenant_id = %s AND id = %s",
        (tenant_id, doc_id))).fetchone()
    if doc is None or doc["deleted"]:
        return {"delete_all": True}
    aset = await (await conn.execute(
        "SELECT hash FROM acl_set WHERE id = %s", (doc["acl_set_id"],))).fetchone() \
        if doc["acl_set_id"] is not None else None
    # acl_hash = the content address of the acl_set, so the backfill can find stale projections in SQL
    return {"version": doc["version"], "acl_hash": aset["hash"] if aset else hashlib.sha256(b"").hexdigest()}


async def run_once(limit: int = 500, tenant_id: UUID | str | None = None) -> int:
    """Process up to `limit` outbox rows into every configured chunk index (AS_INDEX_BACKENDS). Returns the
    number of outbox rows consumed.

    tenant_id restricts the claim (used by tests; the daemon passes None)."""
    tid = str(tenant_id) if tenant_id else None
    async with db.system_conn() as conn:
        rows = await (await conn.execute(
            """SELECT id, tenant_id, doc_id FROM outbox
               WHERE processed_at IS NULL AND (%s::uuid IS NULL OR tenant_id = %s::uuid)
               ORDER BY id LIMIT %s FOR UPDATE SKIP LOCKED""", (tid, tid, limit))).fetchall()
        if not rows:
            return 0
        docs = list(dict.fromkeys((r["tenant_id"], r["doc_id"]) for r in rows))
        # Each writer projects the current state; Postgres in this transaction, OpenSearch before it commits
        # (idempotent, so a failed commit is repaired by the retry).
        for ix in chunk_index.writers():
            await ix.project(conn, docs)
        for t, d in docs:
            plan = await _plan(conn, t, d)
            v, h = (None, None) if plan.get("delete_all") else (plan["version"], plan["acl_hash"])
            await conn.execute(
                """INSERT INTO index_state (tenant_id, doc_id, indexed_version, acl_hash, indexed_at)
                   VALUES (%s, %s, %s, %s, now())
                   ON CONFLICT (tenant_id, doc_id) DO UPDATE SET indexed_version = EXCLUDED.indexed_version,
                     acl_hash = EXCLUDED.acl_hash, indexed_at = now()""", (t, d, v, h))
        await conn.execute("UPDATE outbox SET processed_at = now() WHERE id = ANY(%s)",
                           ([r["id"] for r in rows],))
    await percolate_pending(tid)
    return len(rows)


async def percolate_pending(tenant_id: str | None = None, limit: int = 200) -> int:
    """Percolate every indexed version not yet percolated. Durable: state lives in index_state,
    so a crash between the index commit and percolation is retried on the next pass."""
    async with db.system_conn() as conn:
        rows = await (await conn.execute(
            """SELECT s.tenant_id, s.doc_id, s.indexed_version AS version, d.title
               FROM index_state s JOIN document d ON d.tenant_id = s.tenant_id AND d.id = s.doc_id
               WHERE s.indexed_version IS NOT NULL
                 AND s.percolated_version IS DISTINCT FROM s.indexed_version
                 AND (%s::uuid IS NULL OR s.tenant_id = %s::uuid)
               ORDER BY s.indexed_at LIMIT %s FOR UPDATE OF s SKIP LOCKED""",
            (tenant_id, tenant_id, limit))).fetchall()
        for r in rows:
            chunks = await (await conn.execute(
                "SELECT text FROM chunk WHERE tenant_id = %s AND doc_id = %s AND doc_version = %s "
                "ORDER BY ordinal", (r["tenant_id"], r["doc_id"], r["version"]))).fetchall()
            try:
                await _percolate_doc(r["tenant_id"], r["doc_id"], r["version"], r["title"],
                                     "\n".join(c["text"] for c in chunks))
            except Exception:
                log.exception("percolation failed for %s/%s v%s; will retry",
                              r["tenant_id"], r["doc_id"], r["version"])
                continue
            await conn.execute(
                "UPDATE index_state SET percolated_version = %s WHERE tenant_id = %s AND doc_id = %s",
                (r["version"], r["tenant_id"], r["doc_id"]))
    return len(rows)


async def _percolate_doc(tenant_id: UUID, doc_id: str, version: int, title: str, text: str) -> None:
    monitor_ids = await monitors.percolate(tenant_id, title, text)
    for mid in monitor_ids:
        async with db.system_conn() as conn:
            m = await (await conn.execute(
                "SELECT user_id FROM monitor WHERE tenant_id = %s AND id = %s AND active",
                (tenant_id, UUID(mid)))).fetchone()
        if m is None:
            continue
        # Fresh principals + authoritative readability check, under the tenant's RLS context.
        async with db.tenant_conn(tenant_id) as tconn:
            try:
                p = await acl.principals_for(tconn, tenant_id, m["user_id"])
            except LookupError:
                continue
            readable = await acl.readable_docs(tconn, p, [doc_id])
        if readable.get(doc_id) != version:
            continue
        async with db.system_conn() as conn:
            new = await (await conn.execute(
                """INSERT INTO monitor_event (tenant_id, monitor_id, doc_id, doc_version)
                   VALUES (%s, %s, %s, %s) ON CONFLICT (tenant_id, monitor_id, doc_id, doc_version)
                   DO NOTHING RETURNING monitor_id""", (tenant_id, UUID(mid), doc_id, version))).fetchone()
            if new is not None:  # the monitor's owner is now told about this document: access log
                try:
                    async with conn.transaction():
                        await conn.execute(
                            "INSERT INTO access_log (tenant_id, actor_user_id, actor_kind, action, query, doc_ids) "
                            "SELECT m.tenant_id, m.user_id, u.kind, 'monitor_match', left(m.query, 2000), %s "
                            "FROM monitor m JOIN app_user u ON u.id = m.user_id WHERE m.id = %s",
                            ([doc_id], UUID(mid)))
                except Exception:
                    log.exception("audit_write_failed monitor_match monitor=%s doc=%s", mid, doc_id)


async def _delivery_loop(stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await deliver_once()
        except Exception:
            log.exception("delivery loop error")
        try:
            await asyncio.wait_for(stop.wait(), 2)
        except TimeoutError:
            pass


async def main() -> None:
    from agentsearch.db import rls_check
    await rls_check.check()  # refuse to run with a broken RLS setup
    for name, info in (await chunk_index.setup_all()).items():
        log.info("projector writes chunk index %s: %s", name, info)
    stop = asyncio.Event()
    delivery = asyncio.create_task(_delivery_loop(stop))
    url = settings().system_database_url
    async with await psycopg.AsyncConnection.connect(url, autocommit=True, **db.tls_kwargs(url)) as lc:
        await lc.execute("LISTEN outbox")
        log.info("projector started")
        try:
            while True:
                try:
                    while await run_once() > 0:
                        pass
                except Exception:
                    log.exception("projector batch failed")
                    await asyncio.sleep(2)
                    continue
                # wake on NOTIFY, else poll after 2s
                async for _ in lc.notifies(timeout=2, stop_after=1):
                    break
        finally:
            stop.set()
            await delivery
