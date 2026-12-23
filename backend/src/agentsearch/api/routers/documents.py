"""In-app document viewer: the text of one document for readers the ACL allows.

Citations never carry server paths; files documents are opened here instead. The authoritative check is
`acl.readable_docs` (Postgres, now). Not readable and not existing are indistinguishable (404). Each read writes a
`document_read` audit row."""
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from agentsearch import acl, audit, db, doctext
from agentsearch.api import models as m
from agentsearch.auth import require_scope
from agentsearch.sourceinfo import doc_labels
from agentsearch.types import Principal

router = APIRouter(tags=["documents"], responses=m.errors(401, 403, 404))


class DocumentOut(BaseModel):
    doc_id: str
    version: int
    title: str
    source_name: str
    source_kind: str
    label: str
    external_url: str | None = None
    source_updated_at: datetime | None = None
    content: str


def _nf() -> HTTPException:
    return HTTPException(404, detail={"code": "not_found", "message": "document not found"})


@router.get("/v1/documents/{doc_id:path}", response_model=DocumentOut)
async def get_document(doc_id: str, p: Principal = Depends(require_scope("extract", "search", "chat", "research"))):
    async with db.tenant_conn(p.tenant_id) as conn:
        readable = await acl.readable_docs(conn, p, [doc_id])
        if doc_id not in readable:
            audit.log_access(p, "document_read", doc_ids=[], denied_count=1)
            raise _nf()
        row = (await doctext.texts(conn, [doc_id])).get(doc_id)
        info = (await doc_labels(conn, [doc_id])).get(doc_id)
    if row is None or info is None:
        raise _nf()
    text = row["text"]
    audit.log_access(p, "document_read", doc_ids=[doc_id])
    return {"doc_id": doc_id, "version": row["version"], "title": row["title"] or info["label"],
            "source_name": info["source_name"], "source_kind": info["source_kind"], "label": info["label"],
            "external_url": info["external_url"], "source_updated_at": row["source_updated_at"], "content": text}
