"""GET /v1/admin/health (operator token or tenant admin)."""
from typing import Any

import httpx
from fastapi import APIRouter, Depends

from agentsearch import alerts, db
from agentsearch import index as chunk_index
from agentsearch.api import models as m
from agentsearch.auth import OperatorOrAdmin, require_operator_or_admin
from agentsearch.config import settings
from agentsearch.projector.loop import lag_seconds

router = APIRouter(tags=["admin"], responses=m.errors(401, 403))


@router.get("/v1/admin/health")
async def health(who: OperatorOrAdmin = Depends(require_operator_or_admin)) -> dict[str, Any]:
    out: dict = {}
    try:
        out["projector_lag_seconds"] = await lag_seconds()
    except Exception as e:
        out["projector_lag_seconds"] = None
        out["projector_error"] = str(e)[:200]
    # operator: global count (system role); tenant admin: their own tenant's rows (RLS)
    scope = db.system_conn() if who.is_operator else db.tenant_conn(who.principal.tenant_id)
    async with scope as conn:
        row = await (await conn.execute(
            "SELECT count(*) AS n FROM outbox WHERE processed_at IS NULL")).fetchone()
    out["outbox_pending"] = row["n"]
    async with (db.system_conn() if who.is_operator else db.tenant_conn(who.principal.tenant_id)) as conn:
        # fact layer: live documents whose current version has no extracted card yet (extraction tasks pending)
        row = await (await conn.execute(
            """SELECT count(*) AS n FROM document d LEFT JOIN doc_card c
                 ON c.tenant_id = d.tenant_id AND c.doc_id = d.id AND c.doc_version = d.version
                WHERE NOT d.deleted AND (c.doc_id IS NULL OR c.status = 'pending')""")).fetchone()
    out["facts_pending"] = row["n"]
    out["opensearch_status"] = await alerts.check_opensearch()
    try:  # which chunk index serves search, and its lexical mode (BM25 via pg_textsearch, or tsvector)
        out["chunk_index"] = await chunk_index.describe()
    except Exception as e:
        out["chunk_index"] = {"backend": settings().search_backend, "error": str(e)[:200]}
    for key, url in (("tei_embed", settings().tei_embed_url), ("tei_rerank", settings().tei_rerank_url),
                     ("tei_rerank_fast", settings().tei_rerank_fast_url)):
        try:
            async with httpx.AsyncClient(timeout=3) as c:
                r = await c.get(f"{url}/health")
            out[key] = "ok" if r.status_code == 200 else f"http {r.status_code}"
        except Exception as e:
            out[key] = f"unavailable: {type(e).__name__}"
    return out
