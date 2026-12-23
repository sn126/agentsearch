"""extract(): authoritative check, then current-version text from document_version."""
from agentsearch import acl, db, doctext
from agentsearch.retrieval import excerpts as ex
from agentsearch.retrieval import rerank as rr
from agentsearch.sourceinfo import web_url
from agentsearch.types import ExtractRequest, ExtractResult, Principal

EXTRACT_BUDGET = 800


async def extract(p: Principal, req: ExtractRequest) -> list[ExtractResult]:
    ids = list(dict.fromkeys(req.doc_ids))
    async with db.tenant_conn(p.tenant_id) as conn:
        readable = await acl.readable_docs(conn, p, ids)
        docs = await doctext.texts(conn, list(readable))
    prof = rr.profile()
    # One rerank budget for the whole call: documents are scored in request order, and the ones the
    # cross-encoder does not get to fall back to lexical sentence selection.
    deadline = rr.Deadline.after(rr.budget_s("extract"))
    out: list[ExtractResult] = []
    for d in ids:
        row = docs.get(d)
        if row is None:
            out.append(ExtractResult(doc_id=d, status="not_found"))
            continue
        text = row["text"]
        if req.full:
            content = text
        else:
            sents = ex.dedupe(ex.split_sentences(text))
            if req.objective and len(sents) > 1:
                # bound cross-encoder cost: the lexically most promising sentences, in document order
                sents = [sents[i] for i in ex.lexical_prefilter(sents, req.objective, prof["extract_sentences"])]
                o = await rr.rerank_bounded(req.objective, sents, model=prof["extract_model"],
                                            batch=rr.SENTENCE_BATCH, deadline=deadline)
                scores = rr.fill_with(o.scores, ex.lexical_scores(sents, req.objective))
                content = ex.select_top(sents, scores, EXTRACT_BUDGET)
            else:
                content = ex.select_first(sents, EXTRACT_BUDGET)
        out.append(ExtractResult(doc_id=d, status="ok", doc_version=row["version"], title=row["title"],
                                 uri=web_url(row["uri"]), content=content))
    return out
