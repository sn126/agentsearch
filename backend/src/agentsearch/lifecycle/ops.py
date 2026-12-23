"""Operator commands (`agentsearch lifecycle ...`): what retention and the raw-copy cleanup would delete on an existing
install, and doing it. Every command that deletes has a preview (the default) and needs --apply.
"""
import asyncio
from datetime import timedelta
from typing import Any

from agentsearch import db, lifecycle, objstore
from agentsearch.lifecycle import retention


def _doc_blob_parts(key: str) -> tuple[str, str, int] | None:
    """docs/<tenant>/<doc id with slashes>/<version>.txt -> (tenant, doc id, version)."""
    parts = key.split("/")
    if len(parts) < 4 or parts[0] != "docs" or not parts[-1].endswith(".txt"):
        return None
    try:
        return parts[1], "/".join(parts[2:-1]), int(parts[-1][:-4])
    except ValueError:
        return None


async def _raw_blobs() -> dict[str, list[str]]:
    """Text blobs by fate: `deletable` (the version's text is in Postgres, or the version is gone), `keep` (text only
    in the blob: run `agentsearch index backfill` first), `other` (not a version text)."""
    keys = await asyncio.to_thread(objstore.list_keys, "docs")
    out: dict[str, list[str]] = {"deletable": [], "keep": [], "other": []}
    parsed = [(k, _doc_blob_parts(k)) for k in keys]
    want = [(t, d, v) for _, p in parsed if p for (t, d, v) in [p]]
    keep: set[tuple[str, str, int]] = set()  # versions that exist with no text in Postgres
    async with db.system_conn() as conn:
        for i in range(0, len(want), 1000):
            chunk = want[i:i + 1000]
            rows = await (await conn.execute(
                """SELECT x.t, x.d, x.v FROM unnest(%s::text[], %s::text[], %s::int[]) AS x(t, d, v)
                   JOIN document_version dv ON dv.tenant_id::text = x.t AND dv.doc_id = x.d AND dv.version = x.v
                   WHERE dv.text IS NULL""",
                ([c[0] for c in chunk], [c[1] for c in chunk], [c[2] for c in chunk]))).fetchall()
            keep |= {(r["t"], r["d"], r["v"]) for r in rows}
    for k, p in parsed:
        out["other" if p is None else "keep" if p in keep else "deletable"].append(k)
    return out


async def _staged() -> dict[str, list[str]]:
    async with db.system_conn() as conn:
        live = {r["k"] for r in await (await conn.execute(
            "SELECT payload->>'connector_id' AS k FROM task WHERE kind = 'sync' AND state IN ('queued', 'running')"
        )).fetchall()}
    keys = await asyncio.to_thread(objstore.list_keys, "batches")
    out: dict[str, list[str]] = {"deletable": [], "live_sync": []}
    for k in keys:
        parts = k.split("/")
        out["live_sync" if len(parts) > 3 and parts[2] in live else "deletable"].append(k)
    return out


async def status() -> dict[str, Any]:
    """Counts only (no identifiers): what is open, what the next retention pass and the raw-copy cleanup would
    delete under the current policies."""
    now = lifecycle.now()
    out: dict[str, Any] = {}
    async with db.system_conn() as conn:
        out["erasure_requests"] = {r["state"]: r["n"] for r in await (await conn.execute(
            "SELECT state, count(*) AS n FROM erasure_request GROUP BY state")).fetchall()}
        out["erasure_overdue"] = (await (await conn.execute(
            "SELECT count(*) AS n FROM erasure_request WHERE state IN ('scheduled', 'running') AND due_at < %s",
            (now,))).fetchone())["n"]
        out["soft_deleted_documents_without_erasure"] = (await (await conn.execute(
            """SELECT count(*) AS n FROM document d WHERE d.deleted AND NOT EXISTS (SELECT 1 FROM erasure_request r
               WHERE r.tenant_id = d.tenant_id AND r.kind = 'document' AND r.state IN ('scheduled', 'running')
                 AND r.subject->>'doc_id' = d.id)""")).fetchone())["n"]
        tenants = await (await conn.execute("SELECT id, name FROM tenant ORDER BY name")).fetchall()
    per: dict[str, Any] = {}
    for t in tenants:
        async with db.tenant_conn(t["id"]) as conn:
            p = await retention.policies(conn, t["id"])
            row: dict[str, Any] = {"legal_hold": p.on_hold()}
            d = p.days("runs")
            row["runs_past_retention"] = 0 if d is None or p.on_hold() else (await (await conn.execute(
                "SELECT count(*) AS n FROM run WHERE created_at < %s AND status NOT IN ('queued', 'running')",
                (now - timedelta(days=d),))).fetchone())["n"]
            n = 0
            for c in await (await conn.execute("SELECT id FROM connector")).fetchall():
                d = p.days("superseded_versions", c["id"])
                if d is None or p.on_hold(c["id"]):
                    continue
                n += (await (await conn.execute(
                    """SELECT count(*) AS n FROM document_version v JOIN document d ON d.id = v.doc_id
                       WHERE d.connector_id = %s AND v.version < d.version AND EXISTS (SELECT 1 FROM document_version
                       x WHERE x.doc_id = v.doc_id AND x.version > v.version AND x.created_at < %s)""",
                    (c["id"], now - timedelta(days=d)))).fetchone())["n"]
            row["superseded_versions_past_retention"] = n
        per[t["name"]] = row
    out["tenants"] = per
    blobs, staged = await _raw_blobs(), await _staged()
    out["raw_text_blobs"] = {k: len(v) for k, v in blobs.items()}
    out["staged_batches"] = {k: len(v) for k, v in staged.items()}
    return out


async def clean_raw(apply: bool = False) -> dict[str, Any]:
    """Delete raw copies that are no longer needed: version text blobs whose text is in Postgres (or whose version
    is gone) and staged sync batches of connectors with no live sync. Blobs whose text exists only in the object
    store are kept (run `agentsearch index backfill` first)."""
    blobs, staged = await _raw_blobs(), await _staged()
    out = {"text_blobs_deletable": len(blobs["deletable"]), "text_blobs_kept_no_pg_text": len(blobs["keep"]),
           "staged_batches_deletable": len(staged["deletable"]), "staged_batches_live": len(staged["live_sync"]),
           "applied": apply}
    if not apply:
        return out

    def work() -> int:
        return sum(1 for k in blobs["deletable"] + staged["deletable"] if objstore.delete(k))

    out["objects_deleted"] = await asyncio.to_thread(work)
    refs = blobs["deletable"]
    async with db.system_conn() as conn:
        for i in range(0, len(refs), 1000):
            part = refs[i:i + 1000]
            await conn.execute("UPDATE document_version SET raw_ref = NULL WHERE raw_ref = ANY(%s)", (part,))
            await conn.execute("UPDATE document SET raw_ref = NULL WHERE raw_ref = ANY(%s)", (part,))
    return out
