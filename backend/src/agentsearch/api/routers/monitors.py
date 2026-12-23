"""Monitors API."""
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field

from agentsearch import db
from agentsearch.acl import visible_clause
from agentsearch.api import models as m
from agentsearch.auth import require_scope
from agentsearch.types import Principal

router = APIRouter(tags=["monitors"], responses=m.errors(401, 403, 422))


class MonitorCreate(BaseModel):
    query: str = Field(min_length=1)
    webhook_url: str | None = None


def _not_found() -> HTTPException:
    return HTTPException(404, detail={"code": "not_found", "message": "monitor not found"})


@router.post("/v1/monitors", status_code=201, response_model=m.MonitorOut, responses=m.errors(502))
async def create_monitor(body: MonitorCreate, p: Principal = Depends(require_scope("monitors"))):
    async with db.tenant_conn(p.tenant_id) as conn:
        row = await (await conn.execute(
            """INSERT INTO monitor (tenant_id, user_id, query, webhook_url) VALUES (%s, %s, %s, %s)
               RETURNING id, query, webhook_url, active, created_at""",
            (p.tenant_id, p.user_id, body.query, body.webhook_url))).fetchone()
    # matched in Postgres when the projector indexes a new version (index/monitors.py): nothing to register
    return row


@router.get("/v1/monitors", response_model=m.MonitorList)
async def list_monitors(p: Principal = Depends(require_scope("monitors"))):
    async with db.tenant_conn(p.tenant_id) as conn:
        rows = await (await conn.execute(
            "SELECT id, query, webhook_url, active, created_at FROM monitor WHERE user_id = %s "
            "ORDER BY created_at", (p.user_id,))).fetchall()
    return {"monitors": rows}


@router.get("/v1/monitors/notifications", response_model=m.MonitorNotifications)
async def monitor_notifications(limit: int = Query(50, ge=1, le=200),
                                p: Principal = Depends(require_scope("monitors"))):
    """In-app notifications: the newest matches across this user's monitors, readable documents only.
    `unread` counts matches newer than the user's last POST /v1/monitors/notifications/seen."""
    async with db.tenant_conn(p.tenant_id) as conn:
        seen = await (await conn.execute(
            "SELECT monitors_seen_at FROM app_user WHERE id = %s", (p.user_id,))).fetchone()
        seen_at = seen["monitors_seen_at"] if seen else None
        readable = f"""EXISTS (SELECT 1 FROM document d2 WHERE d2.tenant_id = e.tenant_id AND d2.id = e.doc_id
                               AND {visible_clause('d2')})"""
        rows = await (await conn.execute(
            f"""SELECT e.id, e.monitor_id, mo.query, e.doc_id, e.doc_version, e.created_at,
                       COALESCE(d.title, '') AS title,
                       (%s::timestamptz IS NULL OR e.created_at > %s::timestamptz) AS unread
                FROM monitor_event e
                JOIN monitor mo ON mo.id = e.monitor_id
                LEFT JOIN document d ON d.tenant_id = e.tenant_id AND d.id = e.doc_id
                WHERE mo.user_id = %s AND {readable}
                ORDER BY e.created_at DESC LIMIT %s""",
            (seen_at, seen_at, p.user_id, list(p.principals), limit))).fetchall()
        unread = (await (await conn.execute(
            f"""SELECT count(*) AS n FROM monitor_event e JOIN monitor mo ON mo.id = e.monitor_id
                WHERE mo.user_id = %s AND (%s::timestamptz IS NULL OR e.created_at > %s::timestamptz)
                  AND {readable}""",
            (p.user_id, seen_at, seen_at, list(p.principals)))).fetchone())["n"]
    return {"notifications": rows, "unread": unread}


@router.post("/v1/monitors/notifications/seen", status_code=204)
async def monitor_notifications_seen(p: Principal = Depends(require_scope("monitors"))):
    async with db.tenant_conn(p.tenant_id) as conn:
        await conn.execute("UPDATE app_user SET monitors_seen_at = now() WHERE id = %s", (p.user_id,))
    return Response(status_code=204)


async def _owned(conn, p: Principal, monitor_id: UUID):
    row = await (await conn.execute(
        "SELECT id FROM monitor WHERE id = %s AND user_id = %s", (monitor_id, p.user_id))).fetchone()
    if row is None:
        raise _not_found()


@router.get("/v1/monitors/{monitor_id}/events", response_model=m.MonitorEvents, responses=m.errors(404))
async def monitor_events(monitor_id: UUID, p: Principal = Depends(require_scope("monitors"))):
    async with db.tenant_conn(p.tenant_id) as conn:
        await _owned(conn, p, monitor_id)
        rows = await (await conn.execute(
            "SELECT id, monitor_id, doc_id, doc_version, created_at, delivered_at, attempts, last_error "
            "FROM monitor_event WHERE monitor_id = %s ORDER BY created_at DESC LIMIT 200",
            (monitor_id,))).fetchall()
    return {"events": rows}


@router.delete("/v1/monitors/{monitor_id}", status_code=204, responses=m.errors(404))
async def delete_monitor(monitor_id: UUID, p: Principal = Depends(require_scope("monitors"))):
    async with db.tenant_conn(p.tenant_id) as conn:
        await _owned(conn, p, monitor_id)
        await conn.execute("DELETE FROM monitor WHERE id = %s", (monitor_id,))
