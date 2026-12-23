"""Access log for tenant admins: who read which documents."""
import base64
import csv
import io
import json
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response

from agentsearch import audit, audit_chain, db
from agentsearch.api import models as m
from agentsearch.authz import require_perm
from agentsearch.tenancy import err
from agentsearch.types import Principal

require_audit = require_perm("audit.read")
router = APIRouter(prefix="/v1/tenant", tags=["audit"], dependencies=[Depends(require_audit)],
                   responses=m.errors(401, 403, 422))

Action = Literal[audit.ACTIONS]  # type: ignore[valid-type]
CSV_MAX = 100_000


def _decode_cursor(cursor: str | None) -> int | None:
    if not cursor:
        return None
    try:
        return int(base64.urlsafe_b64decode(cursor.encode()).decode())
    except Exception:
        raise err(400, "invalid_cursor", "cursor is not valid") from None


def _encode_cursor(row_id: int) -> str:
    return base64.urlsafe_b64encode(str(row_id).encode()).decode()


def _like(actor: str | None) -> str | None:
    if not actor or not actor.strip():
        return None
    return "%" + actor.strip().lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


async def _fetch(p: Principal, user_id: UUID | None, doc_id: str | None, action: str | None,
                 since: datetime | None, until: datetime | None, after_id: int | None, limit: int,
                 actor: str | None = None) -> list[dict[str, Any]]:
    """Newest first (by id). `limit + 1` rows are read so the caller can tell whether there is a next page.
    `actor`: case-insensitive substring of the actor's email or label."""
    where, args = ["a.tenant_id = %s"], [p.tenant_id]
    like = _like(actor)
    if like is not None:
        where.append("(lower(COALESCE(a.actor_email, u.email, '')) LIKE %s "
                     "OR lower(COALESCE(a.actor_label, u.display_name, '')) LIKE %s)")
        args += [like, like]
    for cond, val in (("a.actor_user_id = %s", user_id), ("%s = ANY(a.doc_ids)", doc_id), ("a.action = %s", action),
                      ("a.at >= %s", since), ("a.at < %s", until), ("a.id < %s", after_id)):
        if val is not None:
            where.append(cond)
            args.append(val)
    async with db.tenant_conn(p.tenant_id) as conn:
        rows = await (await conn.execute(
            "SELECT a.id, a.at, a.actor_user_id, COALESCE(a.actor_email, u.email) AS actor_email, "
            "COALESCE(a.actor_label, u.display_name, u.email) AS actor_label, a.actor_kind, a.key_id, a.action, a.query, "
            "a.run_id, a.doc_ids, a.denied_count, a.request_id, a.seq, a.target_type, a.target_id, a.details, "
            "a.redacted_at, a.entry_hash FROM access_log a "
            "LEFT JOIN app_user u ON u.id = a.actor_user_id "
            f"WHERE {' AND '.join(where)} ORDER BY a.id DESC LIMIT %s", (*args, limit + 1))).fetchall()
        ids = sorted({d for r in rows[:limit] for d in r["doc_ids"]})
        titles = {t["id"]: t["title"] for t in await (await conn.execute(
            "SELECT id, title FROM document WHERE id = ANY(%s)", (ids,))).fetchall()} if ids else {}
    for r in rows:
        r["documents"] = [{"doc_id": d, "title": titles.get(d)} for d in r["doc_ids"]]
    return rows


@router.get("/audit", response_model=m.AuditPage, responses=m.errors(400))
async def list_audit(user_id: UUID | None = None, doc_id: str | None = None, action: Action | None = None,
                     actor: str | None = Query(default=None, max_length=200,
                                               description="substring of the actor's email or name"),
                     since: datetime | None = Query(default=None, description="inclusive"),
                     until: datetime | None = Query(default=None, description="exclusive"),
                     cursor: str | None = Query(default=None, description="next_cursor of the previous page"),
                     limit: int = Query(default=50, ge=1, le=200), p: Principal = Depends(require_audit)):
    rows = await _fetch(p, user_id, doc_id, action, since, until, _decode_cursor(cursor), limit, actor)
    page = rows[:limit]
    return {"items": page, "next_cursor": _encode_cursor(page[-1]["id"]) if len(rows) > limit else None}


@router.get("/audit/verify", response_model=m.AuditVerifyOut)
async def verify_audit(p: Principal = Depends(require_audit)):
    """Recompute this workspace's audit hash chain and report whether it is intact (docs/security.md)."""
    rep = await audit_chain.verify(p.tenant_id)
    audit.log_event(p.tenant_id, "audit_verified", actor=p, target_type="audit",
                    details={"ok": rep.ok, "rows": rep.rows, "head_seq": rep.head_seq})
    return rep.as_dict()


def _cell(v: Any) -> str:
    """CSV cell; a leading = + - @ (or tab/CR) would be run as a formula by spreadsheets, so it is quoted."""
    s = "" if v is None else str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


@router.get("/audit.csv", response_class=Response, responses={200: {"content": {"text/csv": {"schema": {
    "type": "string"}}}, "description": "CSV of the same rows as /audit (newest first, up to `limit`)"}, **m.errors(400)})
async def audit_csv(user_id: UUID | None = None, doc_id: str | None = None, action: Action | None = None,
                    since: datetime | None = None, until: datetime | None = None,
                    actor: str | None = Query(default=None, max_length=200),
                    limit: int = Query(default=10_000, ge=1, le=CSV_MAX), p: Principal = Depends(require_audit)):
    rows = (await _fetch(p, user_id, doc_id, action, since, until, None, limit, actor))[:limit]
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["id", "at", "actor_user_id", "actor_email", "actor_label", "actor_kind", "key_id", "action", "query", "run_id",
                "doc_ids", "doc_titles", "denied_count", "request_id", "seq", "target_type", "target_id", "details",
                "redacted_at", "entry_hash"])
    for r in rows:
        w.writerow([r["id"], r["at"].isoformat(), r["actor_user_id"], _cell(r["actor_email"]), _cell(r["actor_label"]),
                    r["actor_kind"],
                    r["key_id"] or "", r["action"], _cell(r["query"]), r["run_id"] or "",
                    _cell(" ".join(r["doc_ids"])), _cell(" | ".join(d["title"] or "" for d in r["documents"])),
                    r["denied_count"], r["request_id"] or "", r["seq"], _cell(r["target_type"]),
                    _cell(r["target_id"]), _cell(json.dumps(r["details"]) if r["details"] is not None else None),
                    r["redacted_at"].isoformat() if r["redacted_at"] else "", r["entry_hash"]])
    _log_export(p, "csv", len(rows), user_id, doc_id, action, since, until, actor)
    return Response(out.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="access-log.csv"'})


def _filters(user_id, doc_id, action, since, until, actor) -> dict[str, str | None]:
    return {k: (str(v) if v is not None else None) for k, v in (
        ("user_id", user_id), ("doc_id", doc_id), ("action", action), ("since", since), ("until", until),
        ("actor", actor))}


def _log_export(p: Principal, fmt: str, rows: int, *f) -> None:
    """The export is itself an audit event (who took a copy of the trail, with which filters)."""
    audit.log_event(p.tenant_id, "audit_exported", actor=p, target_type="audit",
                    details={"format": fmt, "rows": rows, "filters": _filters(*f)})


@router.get("/audit.json", responses={200: {"description": "JSON export of the same rows as /audit (newest first, up "
                                            "to `limit`)"}, **m.errors(400)})
async def audit_json(user_id: UUID | None = None, doc_id: str | None = None, action: Action | None = None,
                     since: datetime | None = None, until: datetime | None = None,
                     actor: str | None = Query(default=None, max_length=200),
                     limit: int = Query(default=10_000, ge=1, le=CSV_MAX), p: Principal = Depends(require_audit)):
    from datetime import UTC

    from fastapi.encoders import jsonable_encoder
    rows = (await _fetch(p, user_id, doc_id, action, since, until, None, limit, actor))[:limit]
    _log_export(p, "json", len(rows), user_id, doc_id, action, since, until, actor)
    body = {"exported_at": datetime.now(UTC).isoformat(), "filters": _filters(user_id, doc_id, action, since, until,
                                                                              actor),
            "items": jsonable_encoder(rows)}
    return Response(json.dumps(body, ensure_ascii=False), media_type="application/json; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="access-log.json"'})
