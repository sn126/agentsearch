"""First-run guidance: what is set up in this workspace, for the setup checklist.
Readable by every member; dismissal is stored per user on the server so it holds in every browser."""
from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel

from agentsearch import db
from agentsearch.acl import visible_clause
from agentsearch.api import models as m
from agentsearch.api.routers.connectors import document_counts
from agentsearch.auth import require_human
from agentsearch.types import Principal

router = APIRouter(prefix="/v1/tenant/onboarding", tags=["tenant"], responses=m.errors(401, 403))


class OnboardingOut(BaseModel):
    has_connector: bool
    has_documents: bool
    first_sync_status: str  # state of the most recent sync: none | running | completed | failed | ...
    members: int  # people in the workspace (service accounts excluded)
    role: str
    dismissed: bool
    has_asked: bool  # this user has started at least one chat or research run
    documents: int  # documents in the index (the sum of the connector cards' counts)
    readable_documents: int  # of those, documents this user can read
    sample_titles: list[str]  # up to 3 titles this user can read, for the "ask a first question" example


@router.get("", response_model=OnboardingOut)
async def get_onboarding(p: Principal = Depends(require_human)):
    async with db.tenant_conn(p.tenant_id) as conn:
        connectors = (await (await conn.execute("SELECT count(*) AS n FROM connector")).fetchone())["n"]
        last = await (await conn.execute("SELECT status FROM sync_run ORDER BY started_at DESC LIMIT 1")).fetchone()
        running = await (await conn.execute("SELECT 1 FROM sync_run WHERE status = 'running' LIMIT 1")).fetchone()
        members = (await (await conn.execute("SELECT count(*) AS n FROM app_user WHERE kind = 'human'")).fetchone())["n"]
        dism = await (await conn.execute(
            "SELECT onboarding_dismissed_at FROM app_user WHERE id = %s", (p.user_id,))).fetchone()
        asked = await (await conn.execute("SELECT 1 FROM run WHERE user_id = %s LIMIT 1", (p.user_id,))).fetchone()
        docs = (await (await conn.execute(
            f"SELECT count(*) AS n FROM document d WHERE NOT d.deleted AND {visible_clause('d')}",
            (sorted(p.principals),))).fetchone())["n"]
        total = sum((await document_counts(conn)).values())
        titles = await (await conn.execute(
            f"""SELECT d.title FROM document d WHERE NOT d.deleted AND d.title <> '' AND {visible_clause('d')}
                ORDER BY d.updated_at DESC LIMIT 3""",
            (sorted(p.principals),))).fetchall()
    return {"has_connector": connectors > 0, "has_documents": docs > 0,
            "first_sync_status": "running" if running else (last["status"] if last else "none"),
            "members": members, "role": p.role, "dismissed": bool(dism and dism["onboarding_dismissed_at"]), "has_asked": asked is not None,
            "documents": total, "readable_documents": docs, "sample_titles": [t["title"] for t in titles]}


@router.post("/dismiss", status_code=204)
async def dismiss_onboarding(p: Principal = Depends(require_human)):
    async with db.tenant_conn(p.tenant_id) as conn:
        await conn.execute("UPDATE app_user SET onboarding_dismissed_at = now() WHERE id = %s", (p.user_id,))
    return Response(status_code=204)
