"""Access probes: "user U must (not) see document D", declared by an admin during a pilot and re-checked on demand.
A check evaluates D against U's effective principal set with the read path's own predicate (explain())."""
from __future__ import annotations

from typing import Any
from uuid import UUID

from psycopg import AsyncConnection

from agentsearch.access import explain as E

COLUMNS = ("p.id, p.user_email, p.doc_id, d.title AS doc_title, p.expect, p.note, p.last_result, p.last_visible, "
           "p.last_checked_at, p.created_at")


def _out(r: dict) -> dict:
    return {**{k: r[k] for k in ("id", "doc_id", "doc_title", "expect", "note", "last_result", "last_visible",
                                 "last_checked_at", "created_at")}, "user_key": f"user:{r['user_email']}"}


async def listing(conn: AsyncConnection) -> dict[str, Any]:
    rows = await (await conn.execute(
        f"SELECT {COLUMNS} FROM access_probe p LEFT JOIN document d ON d.id = p.doc_id "
        "ORDER BY p.created_at, p.id")).fetchall()
    items = [_out(r) for r in rows]
    return {"items": items, "passed": sum(i["last_result"] == "pass" for i in items),
            "failed": sum(i["last_result"] in ("fail", "error") for i in items),
            "unchecked": sum(i["last_result"] is None for i in items)}


async def check(conn: AsyncConnection, tenant_id: UUID | str, probe_id: UUID) -> None:
    p = await (await conn.execute("SELECT * FROM access_probe WHERE id = %s", (probe_id,))).fetchone()
    try:
        r = await E.explain(conn, tenant_id, p["user_email"], p["doc_id"], detail=False)
        visible = r["visible"]
        result = "pass" if visible == (p["expect"] == "allow") else "fail"
    except E.NotFound:  # the document was erased or the user removed: the probe can no longer be evaluated
        visible, result = None, "error"
    await conn.execute("UPDATE access_probe SET last_result = %s, last_visible = %s, last_checked_at = now() "
                       "WHERE id = %s", (result, visible, probe_id))


async def create(conn: AsyncConnection, tenant_id: UUID | str, user_ref: str, doc_id: str, expect: str,
                 note: str | None, created_by: UUID | None) -> dict:
    user = await E.resolve_user(conn, tenant_id, user_ref)
    if await (await conn.execute("SELECT 1 FROM document WHERE id = %s", (doc_id,))).fetchone() is None:
        raise E.NotFound("document not found")
    row = await (await conn.execute(
        """INSERT INTO access_probe (tenant_id, user_email, doc_id, expect, note, created_by)
           VALUES (%s, %s, %s, %s, %s, %s)
           ON CONFLICT (tenant_id, user_email, doc_id) DO UPDATE SET expect = EXCLUDED.expect, note = EXCLUDED.note
           RETURNING id""", (str(tenant_id), user["email"], doc_id, expect, note, created_by))).fetchone()
    await check(conn, tenant_id, row["id"])
    r = await (await conn.execute(
        f"SELECT {COLUMNS} FROM access_probe p LEFT JOIN document d ON d.id = p.doc_id WHERE p.id = %s",
        (row["id"],))).fetchone()
    return _out(r)


async def run_all(conn: AsyncConnection, tenant_id: UUID | str) -> dict[str, Any]:
    for r in await (await conn.execute("SELECT id FROM access_probe ORDER BY created_at")).fetchall():
        await check(conn, tenant_id, r["id"])
    return await listing(conn)
