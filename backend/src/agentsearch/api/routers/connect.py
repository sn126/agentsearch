"""Connect framework routes: connector kinds and their
manifests, diagnostics, the OAuth connect flow and "ask your admin" handoffs.

Admin-only except `GET /v1/connectors/kinds` (connectors:read), the OAuth callback (a browser redirect; the single-use
state is the credential) and the public handoff view/complete routes (the `hof_` token is the capability)."""
import json
import logging
import secrets as pysecrets
from datetime import datetime
from typing import Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import RedirectResponse
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field

from agentsearch import db, oauth_broker
from agentsearch.api import models as m
from agentsearch.auth import hash_key, require_scope
from agentsearch.authz import public, require_perm
from agentsearch.config import settings
from agentsearch.connectors import manifests, roots, secrets, service
from agentsearch.connectors.runner import KINDS, ConnectorError
from agentsearch.types import Principal
from agentsearch.workflows import connector_sync

require_connectors = require_perm("connectors.manage")
_PUBLIC = [Depends(public("OAuth redirect / handoff capability link"))]
router = APIRouter(tags=["connectors"], responses=m.errors(401, 403, 422))
log = logging.getLogger(__name__)

DEFAULT_SCHEDULE = "*/15 * * * *"
HANDOFF_PREFIX = "hof_"
NON_SECRET_SUBFIELDS = {"client_id", "client_email", "project_id"}  # parts of a key file that are not secret
VALUE_MAX = 1024
NOTE_MAX = 2000
NO_STORE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


def _err(status: int, code: str, message: str, details: Any = None) -> HTTPException:
    d: dict[str, Any] = {"code": code, "message": message}
    if details is not None:
        d["details"] = details
    return HTTPException(status, detail=d)


async def _manifest(kind: str) -> dict:
    if kind not in KINDS:
        raise _err(400, "unknown_kind", f"unknown connector kind {kind!r}")
    try:
        return await manifests.manifest(kind)
    except ConnectorError as e:
        raise _err(502, "connector_unavailable", str(e)) from e


def _cid(v: str) -> str:
    try:
        return str(UUID(v))
    except ValueError:
        raise _err(404, "not_found", "connector not found") from None


# ---------------------------------------------------------------- models

class Diagnostic(BaseModel):
    id: str
    label: str
    status: Literal["ok", "fail", "pending", "skipped"]
    message: str
    fix: dict[str, str] | None = None


class DiagnoseOut(BaseModel):
    ok: bool
    diagnostics: list[Diagnostic]


class DiagnoseIn(BaseModel):
    kind: str
    method: str
    config: dict[str, Any]


class KindsOut(BaseModel):
    kinds: list[dict[str, Any]]


class OAuthStartIn(BaseModel):
    kind: str
    name: str | None = Field(default=None, max_length=200)  # required unless connector_id (reconnect)
    schedule_cron: str | None = None  # omitted: every 15 minutes (reconnect: unchanged); "": manual only
    connector_id: str | None = None


class OAuthStartOut(BaseModel):
    authorize_url: str


class HandoffIn(BaseModel):
    kind: str
    method: str
    connector_id: str | None = None
    values: dict[str, str] = Field(default_factory=dict)
    note: str | None = Field(default=None, max_length=NOTE_MAX)


class HandoffCreated(BaseModel):
    id: str
    url: str
    expires_at: datetime


class HandoffPublic(BaseModel):
    tenant_display: str
    requester_email: str
    kind_title: str
    method_label: str
    steps: list[dict[str, Any]]
    values: dict[str, str]
    note: str | None
    status: Literal["open", "done", "expired"]
    created_at: datetime


class HandoffCompleteIn(BaseModel):
    note: str | None = Field(default=None, max_length=NOTE_MAX)


class HandoffItem(BaseModel):
    id: str
    kind: str
    method: str
    connector_id: str | None
    requester_email: str
    label: str
    values: dict[str, str]
    note: str | None
    status: Literal["open", "done", "expired"]
    completion_note: str | None
    created_at: datetime
    expires_at: datetime
    completed_at: datetime | None


class HandoffList(BaseModel):
    handoffs: list[HandoffItem]


# ---------------------------------------------------------------- kinds

def _annotate(man: dict) -> dict:
    for meth in man.get("methods") or []:
        if meth.get("provider"):
            available = oauth_broker.provider(meth["provider"]) is not None
            meth["available"] = available
            if not available:
                meth["unavailable_reason"] = "operator_not_configured"
    return man


@router.get("/v1/connectors/kinds", response_model=KindsOut, responses=m.errors(502))
async def connector_kinds(p: Principal = Depends(require_scope("connectors:read"))):
    """Every connector kind's manifest: how it can be connected, the fields of each method, where each secret comes
    from, and the checks `diagnose` runs. OAuth methods carry `available` (the operator configured the provider)."""
    try:
        mans = await manifests.all_manifests()
    except ConnectorError as e:
        raise _err(502, "connector_unavailable", str(e)) from e
    return {"kinds": [_annotate(x) for x in mans]}


# ---------------------------------------------------------------- diagnose

def _result(diags: list[dict]) -> dict:
    return {"ok": service.diagnostics_ok(diags), "diagnostics": diags}


@router.post("/v1/connectors/diagnose", response_model=DiagnoseOut, responses=m.errors(400, 403, 502))
async def diagnose_dry_run(body: DiagnoseIn, p: Principal = Depends(require_connectors)):
    """Test a configuration before creating the connector. Stores nothing."""
    man = await _manifest(body.kind)
    meth = manifests.method(man, body.method)
    if meth is None:
        raise _err(400, "unknown_method", f"{body.kind} has no method {body.method!r}")
    if meth.get("provider"):
        raise _err(400, "invalid_method", "sign-in methods are tested after connecting: use "
                                          "POST /v1/connectors/oauth/start")
    bad = sorted(k for k, v in body.config.items()
                 if k in ("oauth", "access_token", "account_email") or secrets.is_sealed(v))
    if bad:
        raise _err(400, "invalid_config", f"config keys set by the server cannot be sent: {', '.join(bad)}")
    cfg = body.config
    if body.kind == "files":
        async with db.tenant_conn(p.tenant_id) as conn:
            t = await (await conn.execute("SELECT name, allowed_file_roots FROM tenant WHERE id = %s",
                                          (p.tenant_id,))).fetchone()
        roots.ensure_workspace_dir(t["name"])
        try:
            cfg = roots.validate_config(body.kind, cfg, t["name"], list(t["allowed_file_roots"]))
        except roots.RootNotAllowed as e:
            return _result(_root_fail(man, str(e)))
    try:
        return _result(await service.run_diagnose(body.kind, cfg))
    except ConnectorError as e:
        raise _err(502, "connector_unavailable", str(e)) from e


def _root_fail(man: dict, message: str) -> list[dict]:
    checks = man.get("checks") or [{"id": "root", "label": "Folder exists and can be read"}]
    return [{"id": c["id"], "label": c["label"], "status": "fail" if i == 0 else "skipped",
             "message": message if i == 0 else ""} for i, c in enumerate(checks)]


@router.post("/v1/connectors/{connector_id}/diagnose", response_model=DiagnoseOut,
             responses=m.errors(403, 404, 502))
async def diagnose_connector(connector_id: str, p: Principal = Depends(require_connectors)):
    """Run the checks on a stored connector (secrets decrypted server-side; an OAuth grant is refreshed first, and a
    revoked one marks the connector needs_reauth)."""
    cid = _cid(connector_id)
    async with db.tenant_conn(p.tenant_id) as conn:
        row = await (await conn.execute(
            "SELECT c.id, c.kind, c.name, c.config, t.name AS workspace, t.allowed_file_roots FROM connector c "
            "JOIN tenant t ON t.id = c.tenant_id WHERE c.id = %s AND c.status <> 'deleted'", (cid,))).fetchone()
    if row is None:
        raise _err(404, "not_found", "connector not found")
    cfg = await secrets.unseal(p.tenant_id, row["config"] or {})
    try:
        cfg = roots.validate_config(row["kind"], cfg, row["workspace"], list(row["allowed_file_roots"]))
    except roots.RootNotAllowed as e:
        return _result(_root_fail(await _manifest(row["kind"]), str(e)))
    try:
        return _result(await service.diagnose_plain(p.tenant_id, row["kind"], cfg, dict(row)))
    except ConnectorError as e:
        raise _err(502, "connector_unavailable", str(e)) from e


# ---------------------------------------------------------------- OAuth connect

@router.post("/v1/connectors/oauth/start", response_model=OAuthStartOut, responses=m.errors(400, 403, 404, 502))
async def oauth_start(body: OAuthStartIn, p: Principal = Depends(require_connectors)):
    """Begin "Sign in with <provider>": returns the provider URL to send the browser to. With `connector_id` it
    reconnects an existing connector (new grant, status back to active, sync un-paused)."""
    man = await _manifest(body.kind)
    meth = next((x for x in man.get("methods") or [] if x.get("provider")), None)
    if meth is None:
        raise _err(400, "oauth_not_supported", f"{man.get('title', body.kind)} has no sign-in method")
    prov = oauth_broker.provider(meth["provider"])
    if prov is None:
        raise _err(400, "oauth_not_configured",
                   f"Your operator has not set up {meth['provider'].title()} sign-in yet")
    if not secrets.key_configured():
        raise _err(400, "secret_key_missing", secrets.SecretKeyMissing.message)
    name = (body.name or "").strip()
    cid = None
    if body.connector_id:
        cid = _cid(body.connector_id)
        async with db.tenant_conn(p.tenant_id) as conn:
            row = await (await conn.execute(
                "SELECT kind, name FROM connector WHERE id = %s AND status <> 'deleted'", (cid,))).fetchone()
        if row is None or row["kind"] != body.kind:
            raise _err(404, "not_found", "connector not found")
    elif not name:
        raise _err(400, "invalid_request", "name is required")
    record = {"tenant_id": str(p.tenant_id), "user_id": str(p.user_id),
              "key_id": str(p.key_id) if p.key_id else None, "kind": body.kind, "method": meth["id"],
              "name": name or None, "schedule_given": body.schedule_cron is not None,
              "schedule_cron": body.schedule_cron, "connector_id": cid}
    return {"authorize_url": await oauth_broker.authorize_url(prov, list(meth.get("scopes") or []), record)}


@router.get("/v1/connectors/oauth/callback", dependencies=_PUBLIC, status_code=302, response_class=RedirectResponse,
            responses={302: {"description": "to the web app: /connectors?connected=<id> or ?connect_error=<code>"}})
async def oauth_callback(code: str | None = Query(default=None, max_length=4096),
                         state: str | None = Query(default=None, max_length=512),
                         error: str | None = Query(default=None, max_length=256)):
    """The provider redirects here. Exchanges the code (PKCE), stores the grant encrypted, runs the checks and
    creates (or reconnects) the connector. Tokens never appear in the redirect."""
    try:
        cid = await _complete_connect(code, state, error)
    except oauth_broker.OAuthError as e:
        log.info("connect failed: %s", e.code)
        return RedirectResponse(oauth_broker.web_redirect(connect_error=e.code), status_code=302, headers=NO_STORE)
    except Exception as e:
        log.error("connect failed unexpectedly: %s", type(e).__name__)
        return RedirectResponse(oauth_broker.web_redirect(connect_error="connect_failed"), status_code=302,
                                headers=NO_STORE)
    return RedirectResponse(oauth_broker.web_redirect(connected=cid), status_code=302, headers=NO_STORE)


async def _complete_connect(code: str | None, state: str | None, error: str | None) -> str:
    rec = await oauth_broker.take_state(state)  # consumed first, even if the provider reports an error
    if error:
        raise oauth_broker.OAuthError("access_denied" if error == "access_denied" else "exchange_failed",
                                      "the provider reported an error")
    if not code:
        raise oauth_broker.OAuthError("exchange_failed", "the provider sent no authorization code")
    tid = UUID(rec["tenant_id"])
    async with db.app_conn_no_tenant() as conn:
        t = await (await conn.execute("SELECT status FROM tenant WHERE id = %s", (tid,))).fetchone()
    if t is None or t["status"] != "active":
        raise oauth_broker.OAuthError("invalid_state", "the workspace is not active")
    existing = None
    async with db.tenant_conn(tid) as conn:
        u = await (await conn.execute("SELECT role, kind FROM app_user WHERE id = %s", (rec["user_id"],))).fetchone()
        if u is None or u["role"] != "admin" or u["kind"] != "human":
            raise oauth_broker.OAuthError("invalid_state", "the user who started this is no longer an admin")
        if rec.get("connector_id"):
            existing = await (await conn.execute(
                "SELECT * FROM connector WHERE id = %s AND status <> 'deleted'", (rec["connector_id"],))).fetchone()
            if existing is None or existing["kind"] != rec["kind"]:
                raise oauth_broker.OAuthError("invalid_state", "the connector is not in this workspace")
    prov = oauth_broker.registry().get(rec["provider"])
    if prov is None or prov.client_id != rec["client_id"]:
        raise oauth_broker.OAuthError("exchange_failed", "the provider's settings changed during connect")
    tokens = await oauth_broker.exchange_code(prov, code, rec["code_verifier"])
    refresh_token = tokens.get("refresh_token")
    if not isinstance(refresh_token, str) or not refresh_token:
        raise oauth_broker.OAuthError("no_refresh_token", "the provider granted no offline access")
    email = await oauth_broker.account_email(prov, tokens)
    scope = tokens.get("scope")
    scopes = scope.split() if isinstance(scope, str) and scope.strip() else list(rec["scopes"])
    kind = rec["kind"]
    kept = {k: v for k, v in ((existing or {}).get("config") or {}).items()
            if k not in ("oauth", "access_token", "account_email")}
    try:
        diags = await service.run_diagnose(
            kind, {**await secrets.unseal(tid, kept), "access_token": tokens["access_token"]})
    except ConnectorError as e:
        log.warning("connect diagnose unavailable for %s: %s", kind, type(e).__name__)
        diags = []
    if not service.diagnostics_ok(diags):
        await oauth_broker.revoke(prov.name, refresh_token)
        raise oauth_broker.OAuthError("diagnose_failed", service.first_problem(diags))
    grant = {"provider": prov.name, "refresh_token": refresh_token, "scopes": scopes, "account_email": email}
    try:
        # account_email is not secret: kept plain beside the sealed grant so connector responses can show it
        cfg = await secrets.seal(tid, {**kept, "oauth": grant, **({"account_email": email} if email else {})}, {"oauth"})
    except secrets.SecretKeyMissing:
        await oauth_broker.revoke(prov.name, refresh_token)
        raise oauth_broker.OAuthError("connect_failed", "AS_SECRET_KEY is not set") from None
    return await _store_connector(tid, rec, existing, cfg, email)


async def _store_connector(tid: UUID, rec: dict, existing: dict | None, cfg: dict, email: str | None) -> str:
    who = f" as {email}" if email else ""
    async with db.tenant_conn(tid) as conn:
        if existing is None:
            cid = str(uuid4())
            cron = DEFAULT_SCHEDULE if not rec["schedule_given"] else ((rec["schedule_cron"] or "").strip() or None)
            name = rec["name"]
            await conn.execute(
                "INSERT INTO connector (id, tenant_id, kind, name, config, schedule_cron) VALUES (%s, %s, %s, %s, %s, %s)",
                (cid, tid, rec["kind"], name, Jsonb(cfg), cron))
            action = "connector_connected"
        else:
            cid = str(existing["id"])
            cron = existing["schedule_cron"] if not rec["schedule_given"] \
                else ((rec["schedule_cron"] or "").strip() or None)
            name = rec["name"] or existing["name"]
            await conn.execute(
                "UPDATE connector SET config = %s, status = 'active', paused = false, name = %s, schedule_cron = %s "
                "WHERE id = %s", (Jsonb(cfg), name, cron, cid))
            action = "connector_reauth"
        if cron or existing is not None:
            try:
                await connector_sync.set_schedule(str(tid), str(cid), cron, paused=False, conn=conn)
            except Exception as e:
                raise oauth_broker.OAuthError("connect_failed", f"could not schedule: {type(e).__name__}") from None
        await conn.execute(
            "INSERT INTO access_log (tenant_id, actor_user_id, actor_kind, key_id, action, query) "
            "VALUES (%s, %s, 'human', %s, %s, %s)",
            (tid, rec["user_id"], rec.get("key_id"), action, f"{rec['kind']} {name} (oauth{who})"))
    log.info("connector %s %s tenant=%s via oauth provider", cid, action, tid)
    return cid


# ---------------------------------------------------------------- handoffs

def _status(row: dict) -> str:
    if row["status"] == "open" and row["expires_at"] <= datetime.now(row["expires_at"].tzinfo):
        return "expired"
    return row["status"]


async def _derive_value(p: Principal, connector: dict | None, path: str) -> str | None:
    """A non-secret part of a stored secret (e.g. the key file's client_id), for handoffs made from a connector."""
    if connector is None or "." not in path:
        return None
    head, sub = path.split(".", 1)
    sealed = (connector["config"] or {}).get(head)
    if sealed is None or sub not in NON_SECRET_SUBFIELDS:
        return None
    try:
        val = (await secrets.unseal(p.tenant_id, {head: sealed}))[head]
        doc = json.loads(val) if isinstance(val, str) else val
    except Exception:
        return None
    v = doc.get(sub) if isinstance(doc, dict) else None
    return str(v) if v is not None else None


@router.post("/v1/connectors/handoffs", status_code=201, response_model=HandoffCreated,
             responses=m.errors(400, 403, 404, 502))
async def create_handoff(body: HandoffIn, p: Principal = Depends(require_connectors)):
    """Create a link someone else (e.g. the Google Workspace admin) can open without signing in, with the steps
    and the non-secret values they need. Values are limited to the method's `handoff.values`."""
    man = await _manifest(body.kind)
    meth = manifests.method(man, body.method)
    if meth is None:
        raise _err(400, "unknown_method", f"{body.kind} has no method {body.method!r}")
    handoff = meth.get("handoff")
    if not handoff:
        raise _err(400, "no_handoff", f"{meth.get('label', body.method)} has no steps to hand off")
    allowed = list(handoff.get("values") or [])
    fields = {f["key"]: f for f in meth.get("fields") or []}
    for path, val in body.values.items():
        head, _, sub = path.partition(".")
        f = fields.get(head)
        secret = f is not None and f.get("type") in ("secret", "file") and sub not in NON_SECRET_SUBFIELDS
        if path not in allowed or secret:
            raise _err(400, "value_not_allowed", f"{path!r} cannot be handed off", {"allowed": allowed})
        if len(val) > VALUE_MAX:
            raise _err(400, "invalid_request", f"value for {path!r} is too long")
    connector = None
    if body.connector_id:
        cid = _cid(body.connector_id)
        async with db.tenant_conn(p.tenant_id) as conn:
            connector = await (await conn.execute(
                "SELECT id, kind, config FROM connector WHERE id = %s AND status <> 'deleted'", (cid,))).fetchone()
        if connector is None or connector["kind"] != body.kind:
            raise _err(404, "not_found", "connector not found")
    values: dict[str, str] = {}
    for path in allowed:
        if path == "@scopes":
            values[path] = ",".join(meth.get("scopes") or [])
        elif body.values.get(path):
            values[path] = body.values[path]
        elif (v := await _derive_value(p, connector, path)) is not None:
            values[path] = v
    token = HANDOFF_PREFIX + pysecrets.token_urlsafe(32)
    ttl_s = settings().handoff_ttl_days * 86400
    async with db.tenant_conn(p.tenant_id) as conn:
        row = await (await conn.execute(
            """INSERT INTO connector_handoff (tenant_id, token_hash, kind, method, connector_id, requester_user_id,
                 requester_email, kind_title, method_label, label, steps, "values", note, expires_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now() + make_interval(secs => %s))
               RETURNING id, expires_at""",
            (p.tenant_id, hash_key(token), body.kind, body.method, connector["id"] if connector else None,
             p.user_id, p.email or "", man.get("title") or body.kind, meth.get("label") or body.method,
             handoff.get("label") or "", Jsonb(handoff.get("steps") or []), Jsonb(values),
             (body.note or "").strip() or None, ttl_s))).fetchone()
    return {"id": str(row["id"]), "url": settings().web_url.rstrip("/") + "/handoff/" + token,
            "expires_at": row["expires_at"]}


@router.get("/v1/connectors/handoffs", response_model=HandoffList, responses=m.errors(403))
async def list_handoffs(p: Principal = Depends(require_connectors)):
    async with db.tenant_conn(p.tenant_id) as conn:
        rows = await (await conn.execute(
            "SELECT * FROM connector_handoff ORDER BY created_at DESC, id LIMIT 200")).fetchall()
    return {"handoffs": [{
        "id": str(r["id"]), "kind": r["kind"], "method": r["method"],
        "connector_id": str(r["connector_id"]) if r["connector_id"] else None,
        "requester_email": r["requester_email"], "label": r["label"], "values": r["values"], "note": r["note"],
        "status": _status(r), "completion_note": r["completion_note"], "created_at": r["created_at"],
        "expires_at": r["expires_at"], "completed_at": r["completed_at"]} for r in rows]}


async def _handoff_by_token(conn, token: str, lock: bool = False) -> dict:
    if not token.startswith(HANDOFF_PREFIX) or len(token) > 128:
        raise _err(404, "not_found", "this link is not valid")
    row = await (await conn.execute(
        "SELECT h.*, t.name AS tenant_display FROM connector_handoff h JOIN tenant t ON t.id = h.tenant_id "
        "WHERE h.token_hash = %s" + (" FOR UPDATE OF h" if lock else ""), (hash_key(token),))).fetchone()
    if row is None:
        raise _err(404, "not_found", "this link is not valid")
    return row


def _public_view(r: dict) -> dict:
    return {"tenant_display": r["tenant_display"], "requester_email": r["requester_email"],
            "kind_title": r["kind_title"], "method_label": r["method_label"], "steps": r["steps"],
            "values": r["values"], "note": r["note"], "status": _status(r), "created_at": r["created_at"]}


@router.get("/v1/handoffs/{token}", dependencies=_PUBLIC, response_model=HandoffPublic, tags=["handoffs"], responses=m.errors(404))
async def view_handoff(token: str):
    """Public (no sign-in): what was asked, by whom, and the steps. The link itself is the credential."""
    async with db.system_conn() as conn:
        return _public_view(await _handoff_by_token(conn, token))


@router.post("/v1/handoffs/{token}/complete", dependencies=_PUBLIC, response_model=HandoffPublic, tags=["handoffs"],
             responses=m.errors(404, 410))
async def complete_handoff(token: str, body: HandoffCompleteIn | None = None):
    """Public (no sign-in): mark the steps done. Idempotent; an expired link answers 410."""
    async with db.system_conn() as conn:
        row = await _handoff_by_token(conn, token, lock=True)
        st = _status(row)
        if st == "expired":
            raise _err(410, "handoff_expired", "this link has expired; ask for a new one")
        if st == "open":
            note = ((body.note if body else None) or "").strip() or None
            row = {**row, **(await (await conn.execute(
                "UPDATE connector_handoff SET status = 'done', completed_at = now(), completion_note = %s "
                "WHERE id = %s RETURNING status, completed_at, completion_note", (note, row["id"]))).fetchone())}
    return _public_view(row)
