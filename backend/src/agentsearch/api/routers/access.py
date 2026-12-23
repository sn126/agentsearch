"""Access review (permission `access.review`: admin, security_admin). ACL metadata and titles only,
never document content; every view that names who can see what is itself audited.

GET    /v1/tenant/access/explain?user=&doc_id=      why can (or cannot) user U see document D
GET    /v1/tenant/access/audience?doc_id=           who can see D (count, grants with reach, paginated users)
GET    /v1/tenant/access/overshared                 documents reachable by unusually broad principals, ranked
GET    /v1/tenant/access/connectors                 permission status per connector, unresolved principals
GET    /v1/tenant/access/documents?q=               title search (pickers)
GET    /v1/tenant/access/principals?q=              user / group search (pickers)
GET    /v1/tenant/access/probes                     pilot access probes ("U must / must not see D")
POST   /v1/tenant/access/probes                     add (and check) a probe
POST   /v1/tenant/access/probes/run                 re-check every probe
DELETE /v1/tenant/access/probes/{id}
"""
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, Field

from agentsearch import audit, db
from agentsearch.access import explain as E
from agentsearch.access import probes as PR
from agentsearch.access import reach as R
from agentsearch.access import status as S
from agentsearch.api import models as m
from agentsearch.authz import require_perm
from agentsearch.tenancy import err
from agentsearch.types import Principal
from agentsearch.workflows import directory_sync

router = APIRouter(prefix="/v1/tenant/access", tags=["access"], responses=m.errors(401, 403, 422))
REVIEW = require_perm("access.review")


class ProbeIn(BaseModel):
    user: str = Field(min_length=1, max_length=320, description="email, user:<email> or account id")
    doc_id: str = Field(min_length=1, max_length=2048)
    expect: Literal["allow", "deny"]
    note: str | None = Field(None, max_length=500)


class ProbeOut(BaseModel):
    id: UUID
    user_key: str
    doc_id: str
    doc_title: str | None = None
    expect: Literal["allow", "deny"]
    note: str | None = None
    last_result: Literal["pass", "fail", "error"] | None = None
    last_visible: bool | None = None
    last_checked_at: datetime | None = None
    created_at: datetime


class ProbeList(BaseModel):
    items: list[ProbeOut]
    passed: int
    failed: int
    unchecked: int


@router.get("/explain", summary="Why can (or cannot) a user see a document", responses=m.errors(404))
async def explain(user: str = Query(min_length=1, max_length=320), doc_id: str = Query(min_length=1, max_length=2048),
                  p: Principal = Depends(REVIEW)) -> dict[str, Any]:
    async with db.tenant_conn(p.tenant_id) as conn:
        try:
            out = await E.explain(conn, p.tenant_id, user, doc_id, asker_principals=p.principals)
        except E.NotFound as e:
            raise err(404, "not_found", str(e)) from None
        await audit.record(conn, p.tenant_id, "access_explained", actor=p, target_type="document", target_id=doc_id,
                           details={"user": out["user"]["email"], "visible": out["visible"],
                                    "decision": out["decision"]})
    return out


@router.get("/audience", summary="Who can see a document", responses=m.errors(404))
async def audience(doc_id: str = Query(min_length=1, max_length=2048), limit: int = Query(50, ge=1, le=500),
                   offset: int = Query(0, ge=0), p: Principal = Depends(REVIEW)) -> dict[str, Any]:
    async with db.tenant_conn(p.tenant_id) as conn:
        doc = await R.document(conn, doc_id)
        if doc is None:
            raise err(404, "not_found", "document not found")
        out = await R.audience(conn, p.tenant_id, doc, limit, offset)
        await audit.record(conn, p.tenant_id, "access_audience_viewed", actor=p, target_type="document",
                           target_id=doc_id, details={"count": out["count"], "offset": offset})
    return out


@router.get("/overshared", summary="Documents visible to unusually broad principals, most exposed first")
async def overshared(limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0),
                     connector_id: UUID | None = None, min_ratio: float | None = Query(None, ge=0, le=1),
                     sensitive_only: bool = False, p: Principal = Depends(REVIEW)) -> dict[str, Any]:
    async with db.tenant_conn(p.tenant_id) as conn:
        out = await R.overshared(conn, p.tenant_id, limit=limit, offset=offset,
                                 connector_id=str(connector_id) if connector_id else None, min_ratio=min_ratio,
                                 sensitive_only=sensitive_only)
        if offset == 0:  # one event per report view, not per page
            await audit.record(conn, p.tenant_id, "overshare_report_viewed", actor=p, target_type="tenant",
                               target_id=str(p.tenant_id),
                               details={"flagged": out["summary"]["flagged"], "sensitive_only": sensitive_only,
                                        "connector_id": str(connector_id) if connector_id else None})
    return out


@router.get("/connectors", summary="Permission status per connector, unresolved principals, directory sync")
async def connector_permissions(p: Principal = Depends(REVIEW)) -> dict[str, Any]:
    async with db.tenant_conn(p.tenant_id) as conn:
        out = await S.connector_permissions(conn, p.tenant_id)
    out["directory"] = await directory_sync.status(p.tenant_id, 5)
    return out


@router.get("/documents", summary="Find documents by title (metadata only)")
async def documents(q: str = Query("", max_length=200), limit: int = Query(20, ge=1, le=100),
                    p: Principal = Depends(REVIEW)) -> dict[str, Any]:
    pat = "%" + q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    async with db.tenant_conn(p.tenant_id) as conn:
        rows = await (await conn.execute(
            """SELECT d.id AS doc_id, d.title, d.uri, d.connector_id, c.name AS connector_name, d.deleted
                 FROM document d JOIN connector c ON c.id = d.connector_id
                WHERE NOT d.deleted AND (d.title ILIKE %(p)s OR d.id = %(q)s)
                ORDER BY (d.id = %(q)s) DESC, lower(d.title), d.id LIMIT %(n)s""",
            {"p": pat, "q": q.strip(), "n": limit})).fetchall()
    return {"items": rows}


@router.get("/principals", summary="Find users and groups (pickers)")
async def principals(q: str = Query("", max_length=200), kind: Literal["user", "group"] | None = None,
                     limit: int = Query(20, ge=1, le=100), p: Principal = Depends(REVIEW)) -> dict[str, Any]:
    pat = "%" + q.strip().lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    async with db.tenant_conn(p.tenant_id) as conn:
        rows = await (await conn.execute(
            """SELECT p.key, p.kind, p.display_name, p.state,
                      EXISTS (SELECT 1 FROM app_user u WHERE 'user:' || lower(u.email) = p.key) AS has_account,
                      CASE WHEN p.kind = 'group' THEN (SELECT count(*) FROM principal_closure c
                                                         JOIN principal x ON x.id = c.member_id AND x.kind = 'user'
                                                        WHERE c.ancestor_id = p.id) END AS members
                 FROM principal p
                WHERE (lower(p.key) LIKE %(p)s OR lower(coalesce(p.display_name, '')) LIKE %(p)s)
                  AND (%(k)s::text IS NULL OR p.kind = %(k)s)
                  AND NOT EXISTS (SELECT 1 FROM app_user s WHERE s.kind = 'service' AND 'user:' || lower(s.email) = p.key)
                ORDER BY (p.kind = 'user') DESC, p.key LIMIT %(n)s""", {"p": pat, "k": kind, "n": limit})).fetchall()
    return {"items": rows}


@router.get("/probes", response_model=ProbeList, summary="Access probes and their last results")
async def list_probes(p: Principal = Depends(REVIEW)):
    async with db.tenant_conn(p.tenant_id) as conn:
        return await PR.listing(conn)


@router.post("/probes", status_code=201, response_model=ProbeOut, responses=m.errors(404),
             summary="Add an access probe (checked at once)")
async def create_probe(body: ProbeIn, p: Principal = Depends(REVIEW)):
    async with db.tenant_conn(p.tenant_id) as conn:
        try:
            out = await PR.create(conn, p.tenant_id, body.user, body.doc_id, body.expect, body.note, p.user_id)
        except E.NotFound as e:
            raise err(404, "not_found", str(e)) from None
        await audit.record(conn, p.tenant_id, "access_probe_changed", actor=p, target_type="access_probe",
                           target_id=out["id"], details={"set": True, "user": out["user_key"].removeprefix("user:"),
                                                         "doc_id": body.doc_id, "expect": body.expect,
                                                         "result": out["last_result"]})
    return out


@router.post("/probes/run", response_model=ProbeList, summary="Re-check every access probe now")
async def run_probes(p: Principal = Depends(REVIEW)):
    async with db.tenant_conn(p.tenant_id) as conn:
        out = await PR.run_all(conn, p.tenant_id)
        await audit.record(conn, p.tenant_id, "access_probes_run", actor=p, target_type="tenant",
                           target_id=str(p.tenant_id),
                           details={"passed": out["passed"], "failed": out["failed"], "probes": len(out["items"])})
    return out


@router.delete("/probes/{probe_id}", status_code=204, responses=m.errors(404))
async def delete_probe(probe_id: UUID, p: Principal = Depends(REVIEW)):
    async with db.tenant_conn(p.tenant_id) as conn:
        row = await (await conn.execute("DELETE FROM access_probe WHERE id = %s RETURNING user_email, doc_id",
                                        (probe_id,))).fetchone()
        if row is None:
            raise err(404, "not_found", "probe not found")
        await audit.record(conn, p.tenant_id, "access_probe_changed", actor=p, target_type="access_probe",
                           target_id=probe_id, details={"set": False, "user": row["user_email"],
                                                        "doc_id": row["doc_id"]})
    return Response(status_code=204)
