"""Connector management routes.

Members may list connectors and read sync runs; creating, changing, deleting and syncing are admin-only."""
import json
import logging
from typing import Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel

from agentsearch import audit, db, oauth_broker
from agentsearch.api import models as m
from agentsearch.auth import require_scope
from agentsearch.authz import require_perm
from agentsearch.connectors import manifests, roots, secrets, service
from agentsearch.connectors import principals as connector_principals
from agentsearch.connectors.runner import ConnectorError
from agentsearch.ingest import writer
from agentsearch.tasks import cron as cron_mod
from agentsearch.types import Principal
from agentsearch.workflows import connector_sync

require_connectors = require_perm("connectors.manage")
router = APIRouter(tags=["connectors"], responses=m.errors(401, 403, 422))
log = logging.getLogger(__name__)

SECRET_KEYS = secrets.KNOWN_SECRET_KEYS
RESERVED_KEYS = {"oauth", "access_token", "account_email"}  # set by the OAuth broker / worker, never by a client
DEFAULT_SCHEDULE = "*/15 * * * *"


class ConnectorCreate(BaseModel):
    kind: Literal["files", "gdrive", "sharepoint", "smb"]
    name: str
    config: dict[str, Any]
    schedule_cron: str | None = None  # omitted: every 15 minutes; "": manual only


class ConnectorPatch(BaseModel):
    name: str | None = None
    config: dict[str, Any] | None = None
    schedule_cron: str | None = None  # "" removes the schedule
    paused: bool | None = None


def _err(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status, detail={"code": code, "message": message})


def _uuid(v: str) -> str:
    try:
        return str(UUID(v))
    except ValueError:
        raise _err(404, "not_found", "connector not found") from None


def _public(row: dict, last_run: dict | None = None, next_run_at=None, documents: int = 0) -> dict:
    cfg = secrets.mask(row.get("config") or {})
    return {"id": str(row["id"]), "kind": row["kind"], "name": row["name"], "config": cfg,
            "schedule_cron": row["schedule_cron"], "paused": row["paused"], "status": row["status"],
            "created_at": row["created_at"], "last_run": _last_run(last_run), "next_run_at": next_run_at,
            "documents": documents}


def _last_run(r: dict | None) -> dict | None:
    if r is None:
        return None
    errs = r["errors"] or []
    first = errs[0].get("error") if errs and isinstance(errs[0], dict) else (str(errs[0]) if errs else None)
    return {"id": str(r["id"]), "status": r["status"], "started_at": r["started_at"],
            "finished_at": r["finished_at"], "docs_upserted": r["docs_upserted"],
            "docs_deleted": r["docs_deleted"], "docs_skipped": r.get("docs_skipped") or 0,
            "docs_unchanged": r.get("docs_unchanged") or 0,
            "skip_reasons": (r.get("skipped") or {}).get("reasons") or {}, "errors": len(errs), "error": first}


async def document_counts(conn, connector_id: str | None = None) -> dict:
    """connector id -> documents in the index now (not deleted). The setup checklist sums the same numbers."""
    q = ("SELECT d.connector_id, count(*) AS n FROM document d JOIN connector c ON c.id = d.connector_id "
         "WHERE NOT d.deleted AND c.status <> 'deleted'")
    args: tuple = ()
    if connector_id:
        q, args = q + " AND d.connector_id = %s", (connector_id,)
    rows = await (await conn.execute(q + " GROUP BY d.connector_id", args)).fetchall()
    return {r["connector_id"]: r["n"] for r in rows}


async def _tenant(conn, p: Principal) -> dict:
    return await (await conn.execute(
        "SELECT name, allowed_file_roots FROM tenant WHERE id = %s", (p.tenant_id,))).fetchone()


def _check_client_config(config: dict) -> None:
    # `_`-prefixed keys are test hooks of the connectors (fixture files, fake Graph endpoints): never from a client
    bad = sorted(k for k, v in config.items() if k in RESERVED_KEYS or k.startswith("_") or secrets.is_sealed(v))
    if bad:
        raise _err(400, "invalid_config", f"config keys set by the server cannot be sent: {', '.join(bad)}")


async def _secret_keys(kind: str) -> set[str]:
    try:
        return manifests.secret_fields(await manifests.manifest(kind)) | set(SECRET_KEYS)
    except ConnectorError as e:
        raise _err(502, "connector_unavailable", str(e)) from e


async def _diagnose_or_400(p: Principal, kind: str, cfg: dict, connector: dict | None = None) -> None:
    try:
        diags = await service.diagnose_plain(p.tenant_id, kind, cfg, connector)
    except ConnectorError as e:
        raise _err(502, "connector_unavailable", str(e)) from e
    if not service.diagnostics_ok(diags):
        raise HTTPException(400, detail={"code": "invalid_config", "message": service.first_problem(diags),
                                         "details": {"diagnostics": diags}})


async def _validated_config(conn, p: Principal, kind: str, config: dict, connector: dict | None = None) -> dict:
    """Resolve and check the files root (creating the workspace directory on first use), then run the
    connector's diagnostics (400 invalid_config with details.diagnostics unless every check is ok or skipped).
    `config` is plaintext; returns it (root resolved) for sealing."""
    t = await _tenant(conn, p)
    if kind == "files":
        roots.ensure_workspace_dir(t["name"])
    try:
        cfg = roots.validate_config(kind, config, t["name"], list(t["allowed_file_roots"]))
    except roots.RootNotAllowed as e:
        raise _err(400, "root_not_allowed", str(e)) from None
    await _diagnose_or_400(p, kind, cfg, connector)
    return cfg


async def _seal(p: Principal, cfg: dict, keys: set[str]) -> dict:
    try:
        return await secrets.seal(p.tenant_id, cfg, keys)
    except secrets.SecretKeyMissing as e:
        raise _err(400, "secret_key_missing", e.message) from None


def _require_secret_key(cfg: dict, keys: set[str]) -> None:
    if secrets.has_secrets(cfg, keys) and not secrets.key_configured():
        raise _err(400, "secret_key_missing", secrets.SecretKeyMissing.message)


async def _set_schedule(conn, p: Principal, cid: str, cron: str | None, paused: bool) -> None:
    """In the caller's transaction: the connector row and its schedule change together."""
    try:
        await connector_sync.set_schedule(str(p.tenant_id), str(cid), cron, paused=paused, conn=conn)
    except cron_mod.CronError as e:
        raise _err(400, "invalid_schedule", f"could not update schedule: {e}") from e


@router.post("/v1/connectors", status_code=201, response_model=m.ConnectorOut, responses=m.errors(400, 403, 502))
async def create_connector(body: ConnectorCreate, p: Principal = Depends(require_connectors)):
    cron = DEFAULT_SCHEDULE if body.schedule_cron is None else (body.schedule_cron.strip() or None)
    cid = uuid4()
    _check_client_config(body.config)
    keys = await _secret_keys(body.kind)
    _require_secret_key(body.config, keys)  # before any check runs: a secret must never be stored in plaintext
    async with db.tenant_conn(p.tenant_id) as conn:
        cfg = await _seal(p, await _validated_config(conn, p, body.kind, body.config), keys)
        row = await (await conn.execute(
            """INSERT INTO connector (id, tenant_id, kind, name, config, schedule_cron)
               VALUES (%s, %s, %s, %s, %s::jsonb, %s) RETURNING *""",
            (cid, p.tenant_id, body.kind, body.name, json.dumps(cfg), cron))).fetchone()
        if cron:
            await _set_schedule(conn, p, str(cid), cron, False)
        await audit.record(conn, p.tenant_id, "connector_created", actor=p, target_type="connector", target_id=cid,
                           details={"kind": body.kind, "name": body.name, "schedule": cron})
    audit.log_access(p, "connector_connected", query=f"{body.kind} {body.name} (credentials)")
    return _public(row)


async def _next_runs(conn, ids: list) -> dict:
    """{connector_id: next scheduled sync} for the given connectors (unpaused schedules only)."""
    if not ids:
        return {}
    rows = await (await conn.execute(
        "SELECT id, next_fire_at FROM task_schedule WHERE id = ANY(%s) AND NOT paused",
        ([connector_sync.schedule_id_for(str(i)) for i in ids],))).fetchall()
    by_sid = {r["id"]: r["next_fire_at"] for r in rows}
    return {i: by_sid.get(connector_sync.schedule_id_for(str(i))) for i in ids}


@router.get("/v1/connectors", response_model=m.ConnectorList)
async def list_connectors(p: Principal = Depends(require_scope("connectors:read"))):
    async with db.tenant_conn(p.tenant_id) as conn:
        rows = await (await conn.execute(
            "SELECT * FROM connector WHERE status <> 'deleted' ORDER BY created_at")).fetchall()
        runs = await (await conn.execute(
            "SELECT DISTINCT ON (connector_id) * FROM sync_run ORDER BY connector_id, started_at DESC")).fetchall()
        counts = await document_counts(conn)
        t = await _tenant(conn, p)
        nexts = await _next_runs(conn, [r["id"] for r in rows if r["schedule_cron"] and not r["paused"]])
    last = {r["connector_id"]: r for r in runs}
    wd = roots.workspace_dir(t["name"])
    return {"connectors": [_public(r, last.get(r["id"]), nexts.get(r["id"]), counts.get(r["id"], 0)) for r in rows],
            "files": {"default_dir": str(wd) if wd else None, "allowed_roots": list(t["allowed_file_roots"])}}


@router.patch("/v1/connectors/{connector_id}", response_model=m.ConnectorOut, responses=m.errors(400, 403, 404, 502))
async def patch_connector(connector_id: str, body: ConnectorPatch, p: Principal = Depends(require_connectors)):
    cid = _uuid(connector_id)
    async with db.tenant_conn(p.tenant_id) as conn:
        row = await (await conn.execute(
            "SELECT * FROM connector WHERE id = %s AND status <> 'deleted' FOR UPDATE", (cid,))).fetchone()
        if row is None:
            raise _err(404, "not_found", "connector not found")
        name, cfg, cron, paused = row["name"], row["config"], row["schedule_cron"], row["paused"]
        status = row["status"]
        if body.name is not None:
            name = body.name
        if body.config is not None:
            new = dict(body.config)
            new.pop("account_email", None)  # server-set: the signed-in account of the stored grant
            if "account_email" in cfg:
                new["account_email"] = cfg["account_email"]
            for k, v in list(new.items()):  # a masked secret sent back unchanged keeps its stored value
                if v == secrets.MASK and k in cfg:
                    new[k] = cfg[k]
            _check_client_config({k: v for k, v in new.items() if v is not cfg.get(k)})
            if "oauth" in cfg and "oauth" not in new:  # a config edit never drops the OAuth grant
                new["oauth"] = cfg["oauth"]
            keys = await _secret_keys(row["kind"])
            _require_secret_key({k: v for k, v in new.items() if not secrets.is_sealed(v)}, keys)
            plain = await secrets.unseal(p.tenant_id, new)
            checked = await _validated_config(conn, p, row["kind"], plain, None)
            # keep already-sealed values as stored (same plaintext), seal the new ones
            cfg = await _seal(p, {k: (new[k] if secrets.is_sealed(new.get(k)) else v) for k, v in checked.items()}, keys)
            if status == "needs_reauth" and "oauth" not in cfg:
                status = "active"  # credentials replaced: the connector works again
        if body.schedule_cron is not None:
            cron = body.schedule_cron.strip() or None
        if body.paused is not None:
            paused = body.paused
        if (cron, paused) != (row["schedule_cron"], row["paused"]):
            await _set_schedule(conn, p, cid, cron, paused)
        row = await (await conn.execute(
            "UPDATE connector SET name = %s, config = %s::jsonb, schedule_cron = %s, paused = %s, status = %s "
            "WHERE id = %s RETURNING *", (name, json.dumps(cfg), cron, paused, status, cid))).fetchone()
        await audit.record(conn, p.tenant_id, "connector_updated", actor=p, target_type="connector", target_id=cid,
                           details={"changed": sorted(body.model_fields_set),
                                    "config_keys": sorted((body.config or {}).keys())})
        run = await (await conn.execute(
            "SELECT * FROM sync_run WHERE connector_id = %s ORDER BY started_at DESC LIMIT 1", (cid,))).fetchone()
        counts = await document_counts(conn, cid)
        nxt = (await _next_runs(conn, [cid])).get(cid) if cron and not paused else None
    return _public(row, run, nxt, counts.get(row["id"], 0))


@router.delete("/v1/connectors/{connector_id}", status_code=204, responses=m.errors(403, 404))
async def delete_connector(connector_id: str, p: Principal = Depends(require_connectors)):
    """Stops the schedule and any running sync, marks the connector deleted and removes its documents through
    the normal delete path (the outbox then removes them from the index)."""
    cid = _uuid(connector_id)
    async with db.tenant_conn(p.tenant_id) as conn:
        row = await (await conn.execute(
            "UPDATE connector SET status = 'deleted', schedule_cron = NULL WHERE id = %s AND status <> 'deleted' "
            "RETURNING id, kind, name, config", (cid,))).fetchone()
        if row is None:
            raise _err(404, "not_found", "connector not found")
        if secrets.is_sealed((row["config"] or {}).get("oauth")):  # disconnect: forget the grant
            await conn.execute("UPDATE connector SET config = config - 'oauth' WHERE id = %s", (cid,))
        docs = await (await conn.execute(
            "SELECT source_id FROM document WHERE connector_id = %s AND NOT deleted", (cid,))).fetchall()
        await connector_sync.set_schedule(str(p.tenant_id), str(cid), None, conn=conn)
        await connector_sync.cancel_sync(conn, str(cid))  # a running sync stops after its batch
        await audit.record(conn, p.tenant_id, "connector_deleted", actor=p, target_type="connector", target_id=cid,
                           details={"kind": row["kind"], "name": row["name"], "documents": len(docs)})
    for d in docs:
        await writer.delete_document(p.tenant_id, cid, d["source_id"])
    async with db.tenant_conn(p.tenant_id) as conn:  # groups and aliases the connector reported
        await connector_principals.forget(conn, p.tenant_id, cid)
    await _revoke_grant(p, row)
    audit.log_access(p, "connector_disconnected", query=f"{row['kind']} {row['name']}")
    return Response(status_code=204)


async def _revoke_grant(p: Principal, row: dict) -> None:
    """Best effort: tell the provider to revoke a deleted connector's OAuth grant."""
    sealed = (row["config"] or {}).get("oauth")
    if not secrets.is_sealed(sealed):
        return
    try:
        o = (await secrets.unseal(p.tenant_id, {"oauth": sealed}))["oauth"]
        await oauth_broker.revoke(str(o.get("provider")), str(o.get("refresh_token")))
    except Exception as e:
        log.info("could not revoke the grant of connector %s: %s", row["id"], type(e).__name__)


@router.post("/v1/connectors/{connector_id}/sync", status_code=202, response_model=m.SyncStarted,
             responses=m.errors(403, 404, 409))
async def sync_connector(connector_id: str, p: Principal = Depends(require_connectors)):
    cid = _uuid(connector_id)
    try:
        wf_id = await connector_sync.start_sync(str(p.tenant_id), str(cid))
    except connector_sync.ConnectorNotFound:
        raise _err(404, "not_found", "connector not found") from None
    except connector_sync.SyncAlreadyRunning as e:
        raise _err(409, "sync_running", str(e)) from e
    audit.log_event(p.tenant_id, "connector_sync_started", actor=p, target_type="connector", target_id=cid,
                    details={"task_id": str(wf_id)})
    return {"workflow_id": wf_id, "connector_id": cid}


@router.get("/v1/connectors/{connector_id}/runs", response_model=m.SyncRuns, responses=m.errors(404))
async def connector_runs(connector_id: str, p: Principal = Depends(require_scope("connectors:read"))):
    cid = _uuid(connector_id)
    async with db.tenant_conn(p.tenant_id) as conn:
        if await (await conn.execute("SELECT 1 FROM connector WHERE id = %s", (cid,))).fetchone() is None:
            raise _err(404, "not_found", "connector not found")
        rows = await (await conn.execute(
            "SELECT * FROM sync_run WHERE connector_id = %s ORDER BY started_at DESC LIMIT 50", (cid,))).fetchall()
    return {"runs": [{
        "id": str(r["id"]), "connector_id": str(r["connector_id"]), "workflow_id": r["workflow_id"],
        "status": r["status"], "docs_upserted": r["docs_upserted"], "docs_skipped": r["docs_skipped"],
        "docs_unchanged": r.get("docs_unchanged") or 0, "skip_reasons": (r.get("skipped") or {}).get("reasons") or {},
        "docs_deleted": r["docs_deleted"], "errors": r["errors"], "started_at": r["started_at"],
        "finished_at": r["finished_at"], "stats": r.get("stats") or {}} for r in rows]}


DETAIL_RUNS = 20
SKIP_SCAN_RUNS = 50
MAX_SKIPPED_SHOWN = 200


def merge_skips(runs: list[dict], indexed: set[str]) -> tuple[list[dict], dict[str, int]]:
    """Files not indexed right now from recent runs (newest first): the newest report of each file wins, files
    indexed since are dropped. Reason counts take the larger of the listed files and the newest run's complete
    counts (a run lists at most 200 files)."""
    seen: dict[str, dict] = {}
    for r in runs:
        for f in (r.get("skipped") or {}).get("files") or []:
            sid = f.get("source_id")
            if sid and sid not in seen and sid not in indexed:
                seen[sid] = {**f, "at": r["started_at"]}
    files = list(seen.values())
    reasons: dict[str, int] = {}
    for f in files:
        reasons[f.get("reason") or "unsupported"] = reasons.get(f.get("reason") or "unsupported", 0) + 1
    newest = next((r for r in runs if r["status"] != "running" and (r.get("skipped") or {}).get("reasons")), None)
    if newest:
        for k, n in newest["skipped"]["reasons"].items():
            reasons[k] = max(reasons.get(k, 0), int(n))
    return files, reasons


@router.get("/v1/connectors/{connector_id}/details", response_model=m.ConnectorDetails, responses=m.errors(404))
async def connector_details(connector_id: str, p: Principal = Depends(require_scope("connectors:read"))):
    """Documents in the index, recent sync runs and the files the connector could not index (with reasons)."""
    cid = _uuid(connector_id)
    async with db.tenant_conn(p.tenant_id) as conn:
        if await (await conn.execute(
                "SELECT 1 FROM connector WHERE id = %s AND status <> 'deleted'", (cid,))).fetchone() is None:
            raise _err(404, "not_found", "connector not found")
        runs = await (await conn.execute(
            "SELECT * FROM sync_run WHERE connector_id = %s ORDER BY started_at DESC LIMIT %s",
            (cid, SKIP_SCAN_RUNS))).fetchall()
        sids = list({f.get("source_id") for r in runs for f in (r.get("skipped") or {}).get("files") or []} - {None})
        indexed = {r["source_id"] for r in await (await conn.execute(
            "SELECT source_id FROM document WHERE connector_id = %s AND NOT deleted AND source_id = ANY(%s)",
            (cid, sids))).fetchall()} if sids else set()
        counts = await document_counts(conn, cid)
    files, reasons = merge_skips(runs, indexed)
    return {"connector_id": cid, "documents": next(iter(counts.values()), 0),
            "runs": [_last_run(r) for r in runs[:DETAIL_RUNS]], "skipped_files": files[:MAX_SKIPPED_SHOWN],
            "skipped_total": max(len(files), sum(reasons.values())), "skip_reasons": reasons}
