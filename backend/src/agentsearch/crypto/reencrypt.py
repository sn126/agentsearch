"""`agentsearch secrets reencrypt`: move every stored secret to the envelope format under its tenant's current
primary data key. Run once after upgrading to envelope encryption (legacy Fernet values -> envelope), and after `keys
rotate-dek` (values under an older data key -> the new primary). Idempotent: values already current are skipped.

Secret columns (add new ones here so rotation and re-encryption cover them):
  connector.config, directory_source.config  every `{"__enc": ...}` value (purpose connector_secret;
                    connectors/secrets.py seals both)
  tenant_oidc.client_secret_enc                   (purpose oidc_client_secret)
SCIM tokens, API keys, sessions and handoff tokens are stored as SHA-256 hashes, not encrypted, so they need nothing.
"""
from __future__ import annotations

from psycopg.types.json import Jsonb

from agentsearch import audit, db
from agentsearch.connectors import secrets as conn_secrets
from agentsearch.crypto import envelope
from agentsearch.sso import PURPOSE as OIDC_PURPOSE


async def _reseal(tenant_id, token: str, purpose: str, counts: dict, dry_run: bool) -> str | None:
    """-> the new token, or None when the value is already current (or cannot be read)."""
    try:
        if not await envelope.needs_reencrypt(tenant_id, token):
            counts["current"] += 1
            return None
        plain = await envelope.decrypt(tenant_id, token, purpose)
    except envelope.SecretError as e:
        counts["undecryptable"] += 1
        counts["errors"].append(f"{tenant_id}: {e.code}")
        return None
    counts["legacy" if not envelope.is_envelope(token) else "old_dek"] += 1
    return None if dry_run else await envelope.encrypt(tenant_id, plain, purpose)


# tables whose jsonb `config` holds sealed values (connectors/secrets.py), with their row key columns
SEALED_CONFIG_TABLES = {"connector": ("id",), "directory_source": ("tenant_id", "source")}


async def reencrypt_all(dry_run: bool = False) -> dict:
    counts: dict = {"current": 0, "legacy": 0, "old_dek": 0, "undecryptable": 0, "rows_updated": 0, "errors": []}
    tenants_touched: set = set()
    async with db.system_conn() as conn:
        for table, keys in SEALED_CONFIG_TABLES.items():
            rows = await (await conn.execute(
                f"SELECT {', '.join(dict.fromkeys(('tenant_id', *keys)))}, config FROM {table} "
                "WHERE config::text LIKE '%%\"__enc\"%%' FOR UPDATE")).fetchall()
            for r in rows:
                cfg = dict(r["config"] or {})
                changed = False
                for k, v in list(cfg.items()):
                    if conn_secrets.is_sealed(v):
                        new = await _reseal(r["tenant_id"], v[conn_secrets.ENC], conn_secrets.PURPOSE, counts,
                                            dry_run)
                        if new is not None:
                            cfg[k] = {conn_secrets.ENC: new}
                            changed = True
                if changed:
                    await conn.execute(
                        f"UPDATE {table} SET config = %s WHERE {' AND '.join(f'{c} = %s' for c in keys)}",
                        (Jsonb(cfg), *(r[c] for c in keys)))
                    counts["rows_updated"] += 1
                    tenants_touched.add(r["tenant_id"])
        rows = await (await conn.execute(
            "SELECT tenant_id, client_secret_enc FROM tenant_oidc WHERE client_secret_enc IS NOT NULL "
            "FOR UPDATE")).fetchall()
        for r in rows:
            new = await _reseal(r["tenant_id"], r["client_secret_enc"], OIDC_PURPOSE, counts, dry_run)
            if new is not None:
                await conn.execute("UPDATE tenant_oidc SET client_secret_enc = %s WHERE tenant_id = %s",
                                   (new, r["tenant_id"]))
                counts["rows_updated"] += 1
                tenants_touched.add(r["tenant_id"])
        for tid in tenants_touched:
            await audit.record(conn, tid, "secrets_reencrypted", actor_kind="system", target_type="tenant",
                               target_id=tid, details={"kek_uri": envelope.current_kek_uri()})
    counts["dry_run"] = dry_run
    counts["remaining_legacy"] = 0 if dry_run else await count_legacy()
    return counts


async def count_legacy() -> int:
    """Values still in the legacy Fernet format (0 means AS_SECRET_KEY can be removed)."""
    n = 0
    async with db.system_conn() as conn:
        for table in SEALED_CONFIG_TABLES:
            for r in await (await conn.execute(
                    f"SELECT config FROM {table} WHERE config::text LIKE '%%\"__enc\"%%'")).fetchall():
                n += sum(1 for v in (r["config"] or {}).values()
                         if conn_secrets.is_sealed(v) and not envelope.is_envelope(v[conn_secrets.ENC]))
        r = await (await conn.execute(
            "SELECT count(*) AS n FROM tenant_oidc WHERE client_secret_enc IS NOT NULL "
            "AND client_secret_enc NOT LIKE %s", (envelope.PREFIX + "%",))).fetchone()
        n += r["n"]
    return n
