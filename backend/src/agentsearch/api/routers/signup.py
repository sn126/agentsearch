"""Self sign-up with an invite code. No auth."""
from datetime import UTC, datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from agentsearch import db
from agentsearch.api import models as m
from agentsearch.auth import hash_key
from agentsearch.authz import public
from agentsearch.config import settings
from agentsearch.tenancy import check_email, check_workspace, create_tenant_with_admin, err

router = APIRouter(tags=["signup"], dependencies=[Depends(public("self-service signup"))], responses=m.errors(422))


class SignupBody(BaseModel):
    invite_code: str
    workspace: str
    email: str
    display_name: str | None = None


@router.get("/v1/signup/config", response_model=m.SignupConfig)
async def signup_config():
    from agentsearch import google_signin
    return {"mode": settings().signup_mode, "google_sign_in": google_signin.enabled()}


@router.post("/v1/signup", status_code=201, response_model=m.SignupOut, responses=m.errors(400, 403, 409))
async def signup(body: SignupBody):
    if settings().signup_mode != "invite":
        raise err(403, "signup_closed", "sign-up is closed")
    workspace = check_workspace(body.workspace)
    email = check_email(body.email)
    async with db.system_conn() as conn:
        inv = await (await conn.execute(
            "SELECT id, budget_usd, max_uses, uses, expires_at, revoked_at FROM invite WHERE code_hash = %s FOR UPDATE",
            (hash_key(body.invite_code.strip()),))).fetchone()
        if (inv is None or inv["revoked_at"] is not None or inv["uses"] >= inv["max_uses"]
                or (inv["expires_at"] is not None and inv["expires_at"] <= datetime.now(UTC))):
            raise err(400, "invalid_invite", "invite code is invalid, expired or used up")
        await conn.execute("UPDATE invite SET uses = uses + 1 WHERE id = %s", (inv["id"],))
        out = await create_tenant_with_admin(conn, workspace, email, body.display_name, inv["budget_usd"], "signup")
        budget = inv["budget_usd"] if inv["budget_usd"] is not None else settings().default_tenant_budget_usd
    return {**{k: str(v) if k != "api_key" else v for k, v in out.items()}, "workspace": workspace,
            "budget_usd": float(budget)}
