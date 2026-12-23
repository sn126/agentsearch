"""API keys of the calling user; admins may act for any user in their tenant via ?user_id=.
SSO sessions live in the same table (kind='session') but are listed and revoked under /v1/auth/sessions."""
from uuid import UUID

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel

from agentsearch import audit, authz, db
from agentsearch.api import models as m
from agentsearch.auth import require_human
from agentsearch.tenancy import err, insert_key
from agentsearch.types import Principal

router = APIRouter(prefix="/v1/keys", tags=["keys"], responses=m.errors(401, 403, 404, 422))


class NewKey(BaseModel):
    label: str | None = None


async def _target(conn, p: Principal, user_id: UUID | None) -> UUID:
    if user_id is None or user_id == p.user_id:
        return p.user_id
    if not authz.allowed(p, "users.manage"):
        raise err(403, "forbidden", "only admins can manage other users' keys")
    # app_user is under RLS: a user of another tenant is not visible here.
    if await (await conn.execute("SELECT 1 FROM app_user WHERE id = %s", (user_id,))).fetchone() is None:
        raise err(404, "not_found", "user not found")
    return user_id


@router.get("", response_model=list[m.KeyOut])
async def list_keys(user_id: UUID | None = None, p: Principal = Depends(require_human)):
    async with db.tenant_conn(p.tenant_id) as conn:
        uid = await _target(conn, p, user_id)
        rows = await (await conn.execute(
            "SELECT id, label, prefix, scopes, created_at, last_used_at, revoked_at FROM api_key "
            "WHERE tenant_id = %s AND user_id = %s AND kind = 'key' ORDER BY created_at DESC", (p.tenant_id, uid))).fetchall()
    return [{**r, "id": str(r["id"])} for r in rows]


@router.post("", status_code=201, response_model=m.KeyCreated, responses=m.errors(400))
async def create_key(b: NewKey | None = None, user_id: UUID | None = None,
                     p: Principal = Depends(require_human)):
    async with db.tenant_conn(p.tenant_id) as conn:
        uid = await _target(conn, p, user_id)
        if uid != p.user_id and await (await conn.execute(
                "SELECT 1 FROM app_user WHERE id = %s AND kind = 'service'", (uid,))).fetchone():
            raise err(400, "use_service_account_keys",
                      "create keys for service accounts with POST /v1/tenant/service-accounts/{id}/keys")
        k = await insert_key(conn, p.tenant_id, uid, b.label if b else None)
        await audit.record(conn, p.tenant_id, "key_created", actor=p, target_type="api_key", target_id=k["id"],
                           details={"user_id": str(uid), "label": b.label if b else None})
    return {"id": str(k["id"]), "api_key": k["api_key"], "prefix": k["prefix"], "scopes": ["*"]}


@router.delete("/{key_id}", status_code=204)
async def revoke_key(key_id: UUID, user_id: UUID | None = None, p: Principal = Depends(require_human)):
    async with db.tenant_conn(p.tenant_id) as conn:
        uid = await _target(conn, p, user_id)
        r = await (await conn.execute(
            "UPDATE api_key SET revoked_at = COALESCE(revoked_at, now()) "
            "WHERE id = %s AND tenant_id = %s AND user_id = %s AND kind = 'key' RETURNING id", (key_id, p.tenant_id, uid))).fetchone()
        if r is not None:
            await audit.record(conn, p.tenant_id, "key_revoked", actor=p, target_type="api_key", target_id=key_id,
                               details={"user_id": str(uid)})
    if r is None:
        raise err(404, "not_found", "key not found")
    return Response(status_code=204)
