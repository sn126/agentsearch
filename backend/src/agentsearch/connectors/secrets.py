"""Connector secrets at rest.

Secret config values (manifest `secret`/`file` fields and the `oauth` blob) are stored as `{"__enc": "<token>"}`, the
token being `envelope.encrypt(tenant_id, json.dumps(value), "connector_secret")` (the tenant's Tink data key, wrapped
by the deployment KEK). Values written before 1.7 are Fernet tokens under AS_SECRET_KEY until
`agentsearch secrets reencrypt` moves them. They are decrypted only to build the payload of a connector subprocess.
API responses show them as "***".
"""
import json
import logging
from typing import Any
from uuid import UUID

from psycopg.types.json import Jsonb

from agentsearch import db
from agentsearch.crypto import envelope

log = logging.getLogger(__name__)

ENC = "__enc"
MASK = "***"
# Keys treated as secret even without a manifest (masking, the data migration, older rows).
KNOWN_SECRET_KEYS = frozenset({"service_account_json", "password", "token", "secret", "oauth", "access_token"})


class SecretKeyMissing(RuntimeError):
    message = ("No key-encryption key is configured on this deployment, so connector secrets cannot be stored "
               "encrypted. The operator must configure AS_KMS_KEK_URI (for local://, AS_KMS_LOCAL_KEYSET_FILE) first.")

    def __init__(self) -> None:
        super().__init__(self.message)


PURPOSE = "connector_secret"


def key_configured() -> bool:
    return envelope.configured()


def is_sealed(v: Any) -> bool:
    return isinstance(v, dict) and set(v) == {ENC} and isinstance(v[ENC], str)


def has_secrets(cfg: dict, keys: set[str] | frozenset[str]) -> bool:
    return any(k in cfg and cfg[k] not in (None, "") for k in keys)


async def seal(tenant_id: UUID | str, cfg: dict, keys: set[str] | frozenset[str]) -> dict:
    """Encrypt every plaintext value under `keys` (already sealed values stay as they are)."""
    todo = [k for k in keys if k in cfg and cfg[k] not in (None, "") and not is_sealed(cfg[k])]
    if not todo:
        return dict(cfg)
    if not key_configured():
        raise SecretKeyMissing()
    try:
        return {**cfg, **{k: {ENC: await envelope.encrypt(tenant_id, json.dumps(cfg[k]), PURPOSE)} for k in todo}}
    except envelope.SecretError as e:
        if e.code == "secret_key_missing":
            raise SecretKeyMissing() from None
        raise


async def unseal(tenant_id: UUID | str, cfg: dict) -> dict:
    return {k: (json.loads(await envelope.decrypt(tenant_id, v[ENC], PURPOSE)) if is_sealed(v) else v)
            for k, v in cfg.items()}


def mask(cfg: dict) -> dict:
    return {k: (MASK if k in KNOWN_SECRET_KEYS or is_sealed(v) else v) for k, v in (cfg or {}).items()}


async def encrypt_existing() -> dict[str, int]:
    """Data migration `0008_connector_secrets`: encrypt plaintext secret values of existing connectors. Idempotent
    (sealed values are skipped), so it runs on every `cli migrate`. Without a KEK it changes nothing."""
    if not key_configured():
        async with db.system_conn() as conn:
            n = await (await conn.execute(
                "SELECT count(*) AS n FROM connector WHERE config ?| %s", (sorted(KNOWN_SECRET_KEYS),))).fetchone()
        if n["n"]:
            log.warning("no KEK configured: %d connector(s) keep plaintext secrets", n["n"])
        return {"encrypted": 0, "skipped_no_key": n["n"]}
    changed = 0
    async with db.system_conn() as conn:
        rows = await (await conn.execute(
            "SELECT id, tenant_id, config FROM connector WHERE config ?| %s FOR UPDATE",
            (sorted(KNOWN_SECRET_KEYS),))).fetchall()
        for r in rows:
            cfg = r["config"] or {}
            new = await seal(r["tenant_id"], cfg, KNOWN_SECRET_KEYS)
            if new != cfg:
                await conn.execute("UPDATE connector SET config = %s WHERE id = %s", (Jsonb(new), r["id"]))
                changed += 1
    return {"encrypted": changed, "skipped_no_key": 0}
