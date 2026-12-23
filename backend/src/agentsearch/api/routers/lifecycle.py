"""Erasure requests, receipts and retention policies. Reading needs `erasure.read`
(admin, security_admin, auditor); filing erasures and changing retention or legal holds needs `erasure.manage` (admin).

POST   /v1/tenant/erasure-requests/documents   erase one document now (invisible at once, purged within the SLA)
POST   /v1/tenant/erasure-requests/users       erase a user's data (data-subject request)
GET    /v1/tenant/erasure-requests             newest first, filter by state / kind
GET    /v1/tenant/erasure-requests/{id}        status, and the receipt with its digest once completed
POST   /v1/tenant/erasure-requests/{id}/verify recompute the digest; with subject_id, re-run every store's check
GET    /v1/tenant/erasure-tombstones           erased source items kept out of ingestion (hashes only)
DELETE /v1/tenant/erasure-tombstones           let an erased source item be ingested again
GET    /v1/tenant/retention                    effective policies (tenant and per connector) and the defaults
PUT    /v1/tenant/retention                    set one policy (days null = keep forever)
DELETE /v1/tenant/retention                    remove one policy (back to the default)
"""
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, Field

from agentsearch import db
from agentsearch.api import models as m
from agentsearch.authz import require_perm
from agentsearch.lifecycle import events, pipeline, retention
from agentsearch.tenancy import err
from agentsearch.types import Principal

router = APIRouter(prefix="/v1/tenant", tags=["lifecycle"],
                   responses=m.errors(401, 403, 404, 422))

State = Literal["scheduled", "running", "completed", "failed", "cancelled"]
READ = require_perm("erasure.read")  # admin, security_admin, auditor: requests, receipts, policies
MANAGE = require_perm("erasure.manage")  # admin: file erasures, lift tombstones, set retention and holds
PolicyKind = Literal["runs", "superseded_versions", "deleted_documents", "unseen_documents", "legal_hold"]


class DocumentErasureIn(BaseModel):
    doc_id: str = Field(description="the document id (`<connector id>:<source id>`)")


class UserErasureIn(BaseModel):
    user_id: UUID


class ErasureRequestOut(BaseModel):
    id: UUID
    kind: Literal["document", "user"]
    reason: Literal["source_deleted", "admin_request", "retention", "subject_request"]
    state: State
    subject_key: str = Field(description="sha256 of the subject; the clear id is dropped when the purge completes")
    subject: dict[str, Any] | None = Field(None, description="clear identifiers, only while the request is open")
    requested_by: UUID | None = None
    requested_at: datetime
    run_after: datetime
    due_at: datetime = Field(description="requested_at + the erasure SLA")
    started_at: datetime | None = None
    completed_at: datetime | None = None
    overdue: bool = False
    error: str | None = None
    receipt: dict[str, Any] | None = Field(None, description="per-store counts, times and verification")
    receipt_digest: str | None = Field(None, description="sha256 of the canonical JSON of `receipt`")


class ErasurePage(BaseModel):
    items: list[ErasureRequestOut]


class VerifyIn(BaseModel):
    subject_id: str | None = Field(None, description="document id or user id: re-run every store's check for it")


class VerifyOut(BaseModel):
    request_id: UUID
    digest_ok: bool
    receipt_digest: str | None
    subject_matches: bool | None = None
    remaining: dict[str, int] | None = None
    verified: bool | None = None


class TombstoneIn(BaseModel):
    connector_id: UUID
    source_id: str


class PolicyIn(BaseModel):
    kind: PolicyKind
    connector_id: UUID | None = None
    days: int | None = Field(None, ge=0, description="null: keep forever (ignored for legal_hold)")


class PolicyOut(BaseModel):
    kind: PolicyKind
    connector_id: UUID | None
    days: int | None
    updated_by: UUID | None = None
    updated_at: datetime


class RetentionOut(BaseModel):
    policies: list[PolicyOut]
    defaults: dict[str, float | None] = Field(description="deployment defaults in days (configuration)")
    erasure_sla_hours: float


def _out(r: dict) -> dict:
    from agentsearch import lifecycle
    return {**r, "overdue": r["state"] in ("scheduled", "running") and lifecycle.now() > r["due_at"]}


async def _get(conn, rid: UUID) -> dict:
    r = await (await conn.execute("SELECT * FROM erasure_request WHERE id = %s", (rid,))).fetchone()
    if r is None:
        raise err(404, "not_found", "erasure request not found")
    return r


@router.post("/erasure-requests/documents", status_code=202, response_model=ErasureRequestOut)
async def erase_document(body: DocumentErasureIn, p: Principal = Depends(MANAGE)):
    async with db.tenant_conn(p.tenant_id) as conn:
        try:
            req = await pipeline.file_document(conn, p.tenant_id, body.doc_id, "admin_request", p)
        except pipeline.NotFound:
            raise err(404, "not_found", "document not found") from None
        return _out(await _get(conn, req["id"]))


@router.post("/erasure-requests/users", status_code=202, response_model=ErasureRequestOut, responses=m.errors(409))
async def erase_user(body: UserErasureIn, p: Principal = Depends(MANAGE)):
    if body.user_id == p.user_id:
        raise err(409, "self_erasure", "an admin cannot erase their own account; ask another admin")
    async with db.tenant_conn(p.tenant_id) as conn:
        try:
            req = await pipeline.file_user(conn, p.tenant_id, body.user_id, p)
        except pipeline.NotFound:
            raise err(404, "not_found", "user not found") from None
        except pipeline.Conflict as e:
            raise err(409, e.code, e.message) from None
        return _out(await _get(conn, req["id"]))


@router.get("/erasure-requests", response_model=ErasurePage)
async def list_requests(state: State | None = None, kind: Literal["document", "user"] | None = None,
                        limit: int = Query(50, ge=1, le=500), p: Principal = Depends(READ)):
    async with db.tenant_conn(p.tenant_id) as conn:
        rows = await (await conn.execute(
            "SELECT * FROM erasure_request WHERE (%s::text IS NULL OR state = %s) AND (%s::text IS NULL OR kind = %s) "
            "ORDER BY requested_at DESC, id LIMIT %s", (state, state, kind, kind, limit))).fetchall()
    return {"items": [_out(r) for r in rows]}


@router.get("/erasure-requests/{request_id}", response_model=ErasureRequestOut)
async def get_request(request_id: UUID, p: Principal = Depends(READ)):
    async with db.tenant_conn(p.tenant_id) as conn:
        return _out(await _get(conn, request_id))


@router.post("/erasure-requests/{request_id}/verify", response_model=VerifyOut, responses=m.errors(409))
async def verify(request_id: UUID, body: VerifyIn, p: Principal = Depends(READ)):
    try:
        return await pipeline.verify_receipt(p.tenant_id, request_id, body.subject_id)
    except pipeline.NotFound:
        raise err(404, "not_found", "erasure request not found") from None
    except pipeline.Conflict as e:
        raise err(409, e.code, e.message) from None


class TombstoneOut(BaseModel):
    connector_id: UUID
    connector_name: str | None = None
    source_key: str = Field(description="sha256 of connector and source id; the clear id is not stored")
    persistent: bool
    request_id: UUID | None = None
    request_state: State | None = None
    created_at: datetime


class TombstonePage(BaseModel):
    items: list[TombstoneOut]


@router.get("/erasure-tombstones", response_model=TombstonePage)
async def list_tombstones(limit: int = Query(200, ge=1, le=1000), p: Principal = Depends(READ)):
    """Erased source items the writer refuses to ingest again (until the source changes them or an admin lifts it)."""
    async with db.tenant_conn(p.tenant_id) as conn:
        rows = await (await conn.execute(
            """SELECT t.connector_id, c.name AS connector_name, t.source_key, t.persistent, t.request_id,
                      r.state AS request_state, t.created_at
                 FROM erasure_tombstone t LEFT JOIN connector c ON c.id = t.connector_id
                 LEFT JOIN erasure_request r ON r.id = t.request_id
                ORDER BY t.created_at DESC LIMIT %s""", (limit,))).fetchall()
    return {"items": rows}


@router.delete("/erasure-tombstones", status_code=204, responses=m.errors(409))
async def lift_tombstone(body: TombstoneIn, p: Principal = Depends(MANAGE)):
    async with db.tenant_conn(p.tenant_id) as conn:
        if not await pipeline.lift_tombstone(conn, p.tenant_id, body.connector_id, body.source_id):
            raise err(404, "not_found", "no tombstone for this item, or its erasure is still running")
    return Response(status_code=204)


async def _policies(conn) -> list[dict]:
    return await (await conn.execute(
        "SELECT kind, connector_id, days, updated_by, updated_at FROM retention_policy "
        "ORDER BY kind, connector_id NULLS FIRST")).fetchall()


@router.get("/retention", response_model=RetentionOut)
async def get_retention(p: Principal = Depends(READ)):
    from agentsearch.config import settings
    async with db.tenant_conn(p.tenant_id) as conn:
        rows = await _policies(conn)
    return {"policies": rows, "defaults": retention.defaults(), "erasure_sla_hours": settings().erasure_sla_hours}


async def _check_connector(conn, cid: UUID | None) -> None:
    if cid is not None and await (await conn.execute("SELECT 1 FROM connector WHERE id = %s",
                                                     (cid,))).fetchone() is None:
        raise err(404, "not_found", "connector not found")


@router.put("/retention", response_model=PolicyOut)
async def put_retention(body: PolicyIn, p: Principal = Depends(MANAGE)):
    if body.kind == "runs" and body.connector_id is not None:
        raise err(422, "invalid_scope", "run retention is per tenant, not per connector")
    async with db.tenant_conn(p.tenant_id) as conn:
        await _check_connector(conn, body.connector_id)
        await conn.execute(
            "DELETE FROM retention_policy WHERE kind = %s AND connector_id IS NOT DISTINCT FROM %s::uuid",
            (body.kind, body.connector_id))
        row = await (await conn.execute(
            "INSERT INTO retention_policy (tenant_id, kind, connector_id, days, updated_by) VALUES (%s, %s, %s, %s, %s) "
            "RETURNING kind, connector_id, days, updated_by, updated_at",
            (p.tenant_id, body.kind, body.connector_id, None if body.kind == "legal_hold" else body.days,
             p.user_id))).fetchone()
        await events.emit(conn, p.tenant_id, "legal_hold_changed" if body.kind == "legal_hold" else "retention_changed",
                          actor=p, target_type="connector" if body.connector_id else "tenant",
                          target_id=str(body.connector_id or p.tenant_id),
                          details={"kind": body.kind, "days": row["days"], "set": True})
    return row


@router.delete("/retention", status_code=204)
async def delete_retention(kind: PolicyKind, connector_id: UUID | None = None, p: Principal = Depends(MANAGE)):
    async with db.tenant_conn(p.tenant_id) as conn:
        cur = await conn.execute("DELETE FROM retention_policy WHERE kind = %s AND connector_id IS NOT DISTINCT FROM %s::uuid",
                                 (kind, connector_id))
        if cur.rowcount == 0:
            raise err(404, "not_found", "no such policy")
        await events.emit(conn, p.tenant_id, "legal_hold_changed" if kind == "legal_hold" else "retention_changed",
                          actor=p, target_type="connector" if connector_id else "tenant",
                          target_id=str(connector_id or p.tenant_id), details={"kind": kind, "set": False})
    return Response(status_code=204)
