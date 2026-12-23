"""Connector config at run time: diagnostics, decrypting secrets for
the connector subprocess, exchanging the OAuth refresh token for an access token, and the needs_reauth transition.

The connector process never sees the refresh token: `runtime_config` replaces the `oauth` blob with
`access_token`."""
import logging
from typing import Any
from uuid import UUID

from agentsearch import alerts, db, oauth_broker
from agentsearch.connectors import manifests, secrets
from agentsearch.connectors.runner import ConnectorError, run_op

log = logging.getLogger(__name__)

PASSING = ("ok", "skipped")
GRANT_KEYS = ("oauth", "account_email")  # the stored OAuth grant; the connector process gets an access token


def diagnostics_ok(diags: list[dict]) -> bool:
    return bool(diags) and all(d.get("status") in PASSING for d in diags)


def first_problem(diags: list[dict]) -> str:
    bad = next((d for d in diags if d.get("status") not in PASSING), None)
    return (bad or {}).get("message") or "connector check failed"


def _clean(d: dict) -> dict:
    out = {k: d.get(k) for k in ("id", "label", "status", "message")}
    out["message"] = out["message"] or ""
    fix = d.get("fix")
    if isinstance(fix, dict) and isinstance(fix.get("url"), str) and fix["url"].startswith("https://"):
        out["fix"] = {"label": str(fix.get("label") or "Fix"), "url": fix["url"]}
    return out


async def run_diagnose(kind: str, cfg: dict) -> list[dict]:
    """Run the connector's `diagnose` op on a plaintext runtime config (no `oauth` blob)."""
    recs = await run_op(kind, "diagnose", {"config": cfg})
    diags = [_clean(r) for r in recs if r.get("type") == "diagnostic"]
    if not diags:
        raise ConnectorError(f"connector {kind} diagnose emitted no diagnostics")
    return diags


async def revoked_diagnostics(kind: str, message: str = "Access was revoked; reconnect") -> list[dict]:
    """What diagnose reports for an OAuth connector whose refresh failed: token fails, the rest are skipped."""
    m = manifests.method(await manifests.manifest(kind), "oauth") or {}
    checks = m.get("checks") or [{"id": "token", "label": "Sign-in is still valid"}]
    out = []
    for c in checks:
        failed = c["id"] == "token"
        out.append({"id": c["id"], "label": c["label"], "status": "fail" if failed else "skipped",
                    "message": message if failed else ""})
    if not any(c["id"] == "token" for c in checks):
        out.insert(0, {"id": "token", "label": "Sign-in is still valid", "status": "fail", "message": message})
    return out


async def diagnose_plain(tenant_id: UUID | str, kind: str, cfg: dict, connector: dict | None = None) -> list[dict]:
    """Diagnose a plaintext (unsealed) stored-form config: an `oauth` blob is first exchanged for an access token.
    A refused refresh reports the token check as failed (and marks a stored connector needs_reauth)."""
    if isinstance(cfg.get("oauth"), dict):
        try:
            rt = await _access_config(cfg)
        except oauth_broker.ReauthRequired as e:
            if connector is not None:
                await mark_needs_reauth(tenant_id, connector["id"], connector["kind"], connector["name"])
            return await revoked_diagnostics(kind, e.message)
        except oauth_broker.OAuthError as e:
            return [{"id": "token", "label": "Sign-in is still valid", "status": "fail", "message": e.message}]
        return await run_diagnose(kind, rt)
    return await run_diagnose(kind, cfg)


async def _access_config(cfg: dict) -> dict:
    o = cfg["oauth"]
    token = await oauth_broker.refresh(str(o.get("provider")), str(o.get("refresh_token")))
    return {**{k: v for k, v in cfg.items() if k not in GRANT_KEYS}, "access_token": token}


async def runtime_config(tenant_id: UUID | str, connector: dict, cfg: dict | None = None, *,
                         need_token: bool = True) -> dict:
    """The config a connector subprocess gets: secrets decrypted; an OAuth grant replaced by a fresh access token
    (or simply dropped when `need_token` is False). On a refused refresh the connector is marked needs_reauth and
    ReauthRequired is raised."""
    plain = await secrets.unseal(tenant_id, cfg if cfg is not None else (connector.get("config") or {}))
    if not isinstance(plain.get("oauth"), dict):
        return plain
    if not need_token:
        return {k: v for k, v in plain.items() if k not in GRANT_KEYS}
    try:
        return await _access_config(plain)
    except oauth_broker.ReauthRequired:
        await mark_needs_reauth(tenant_id, connector["id"], connector["kind"], connector["name"])
        raise


async def mark_needs_reauth(tenant_id: UUID | str, connector_id: Any, kind: str, name: str) -> bool:
    """status = needs_reauth, sync paused (row and its schedule), tenant alert. Returns True on the
    transition (False if it was already marked or deleted)."""
    async with db.tenant_conn(tenant_id) as conn:
        row = await (await conn.execute(
            "UPDATE connector SET status = 'needs_reauth', paused = true WHERE id = %s AND status = 'active' "
            "RETURNING schedule_cron", (connector_id,))).fetchone()
        t = await (await conn.execute("SELECT name FROM tenant WHERE id = %s", (tenant_id,))).fetchone()
        if row is not None and row["schedule_cron"]:
            from agentsearch.tasks import schedules
            from agentsearch.workflows import connector_sync
            await schedules.set_paused(conn, connector_sync.schedule_id_for(str(connector_id)), True)
    if row is None:
        return False
    log.warning("connector %s (tenant %s) needs to be reconnected: OAuth refresh refused", connector_id, tenant_id)
    await alerts.fire_now(alerts.needs_reauth_finding(connector_id, kind, name, t["name"] if t else "?"))
    return True
