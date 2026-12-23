from fastapi import APIRouter, Depends

from agentsearch import audit, db
from agentsearch.api import models as m
from agentsearch.auth import require_scope
from agentsearch.retrieval import extract, search
from agentsearch.sourceinfo import doc_labels
from agentsearch.types import ExtractRequest, ExtractResult, Principal, SearchRequest, SearchResponse

router = APIRouter(tags=["search"], responses=m.errors(401, 403, 422))


@router.post("/v1/search", response_model=SearchResponse)
async def post_search(req: SearchRequest, p: Principal = Depends(require_scope("search"))):
    res = await search(p, req)
    async with db.tenant_conn(p.tenant_id) as conn:
        info = await doc_labels(conn, [r.doc_id for r in res.results])
    for r in res.results:
        i = info.get(r.doc_id)
        if i:
            r.source_name, r.source_kind, r.label, r.external_url = (
                i["source_name"], i["source_kind"], i["label"], i["external_url"])
    # After the authoritative ACL check: only documents actually returned; dropped ones are counted.
    audit.log_access(p, "search", query=req.objective, doc_ids=[r.doc_id for r in res.results],
                     denied_count=res.stats.get("acl_dropped", 0))
    return res


@router.post("/v1/extract")
async def post_extract(req: ExtractRequest,
                       p: Principal = Depends(require_scope("extract"))) -> dict[str, list[ExtractResult]]:
    results = await extract(p, req)
    # not_found covers both missing and unreadable documents (they are indistinguishable by design).
    audit.log_access(p, "extract", query=req.objective, doc_ids=[r.doc_id for r in results if r.status == "ok"],
                     denied_count=sum(1 for r in results if r.status != "ok"))
    return {"results": results}
