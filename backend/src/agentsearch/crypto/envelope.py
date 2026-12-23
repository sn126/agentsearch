"""Application envelope encryption: per-tenant Tink data keys wrapped by a KEK.

- Each tenant has one Tink AEAD keyset (AES256-GCM data keys, "DEKs") in `tenant_keyset`, stored only wrapped by the
  KEK named in AS_KMS_KEK_URI (crypto/kms.py), with the tenant id as associated data. It is created on first use.
- A secret is encrypted with the tenant keyset's primary key and the associated data
  `agentsearch:<tenant id>:<purpose>`, so a ciphertext cannot be replayed into another tenant or another field kind.
  Stored form: `as2:` + urlsafe base64 of the Tink ciphertext (its 5-byte prefix names the data key).
- Unwrapped keysets are cached in process memory for AS_DEK_CACHE_TTL_S, so the KMS is called once per tenant per
  TTL per process, not per decrypt.
- Rotation: `rotate_dek` adds a new data key and makes it primary (old ciphertexts still open; `secrets reencrypt`
  moves them); `rewrap_all` re-wraps every keyset under the current KEK (KEK rotation: set AS_KMS_KEK_URI to the new
  key and AS_KMS_PREVIOUS_KEK_URIS to the old one, run `keys rewrap`, then drop the old one). Only the current and
  previous KEK URIs are accepted when unwrapping, so a row pointing at some other KMS is refused.
- `shred` deletes a tenant's keyset: every secret of the tenant becomes unrecoverable (whole-tenant erasure).
- Values written before envelope encryption are Fernet tokens under AS_SECRET_KEY (crypto/legacy.py); `decrypt` still reads
  them, and `secrets reencrypt` (crypto/reencrypt.py) moves them to this format once.
"""
from __future__ import annotations

import asyncio
import base64
import time
from dataclasses import dataclass
from uuid import UUID

import tink
from tink import _insecure_keyset_handle as insecure
from tink import aead, proto_keyset_format, secret_key_access

from agentsearch import db
from agentsearch.config import settings
from agentsearch.crypto import kms, legacy

PREFIX = "as2:"


class SecretError(Exception):
    """Encryption/decryption failure with a stable code: secret_key_missing (no usable KEK), secret_undecryptable."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class _Entry:
    handle: tink.KeysetHandle
    primitive: aead.Aead
    kek_uri: str
    expires: float


_cache: dict[str, _Entry] = {}
_locks: dict[str, asyncio.Lock] = {}


def invalidate(tenant_id: UUID | str | None = None) -> None:
    if tenant_id is None:
        _cache.clear()
    else:
        _cache.pop(str(tenant_id), None)


def current_kek_uri() -> str:
    return settings().kms_kek_uri.strip()


def accepted_kek_uris() -> list[str]:
    prev = [u.strip() for u in settings().kms_previous_kek_uris.split(",") if u.strip()]
    return [current_kek_uri(), *prev]


def _aad(tenant_id: UUID | str, purpose: str) -> bytes:
    return f"agentsearch:{tenant_id}:{purpose}".encode()


def _keyset_aad(tenant_id: UUID | str) -> bytes:
    return f"agentsearch-tenant-keyset:{tenant_id}".encode()


def _kek(uri: str) -> kms.Kek:
    if uri not in accepted_kek_uris():
        raise SecretError("secret_undecryptable",
                          f"the tenant keyset is wrapped by a KEK this deployment does not accept ({uri}); add it "
                          "to AS_KMS_PREVIOUS_KEK_URIS and run `agentsearch keys rewrap`")
    try:
        return kms.kek_for(uri)
    except kms.KmsError as e:
        raise SecretError("secret_key_missing", str(e)) from None


def configured() -> bool:
    """True when the current KEK can be built (configuration present; does not call a remote KMS)."""
    try:
        kms.kek_for(current_kek_uri())
        return True
    except kms.KmsError:
        return False


def _wrap(handle: tink.KeysetHandle, tenant_id: UUID | str, kek: kms.Kek) -> bytes:
    try:
        return proto_keyset_format.serialize_encrypted(handle, kms.tink_aead(kek), _keyset_aad(tenant_id))
    except kms.KmsError as e:
        raise SecretError("secret_key_missing", str(e)) from None


def _unwrap(blob: bytes, tenant_id: UUID | str, kek: kms.Kek) -> tink.KeysetHandle:
    try:
        return proto_keyset_format.parse_encrypted(blob, kms.tink_aead(kek), _keyset_aad(tenant_id))
    except (kms.KmsError, tink.TinkError) as e:
        raise SecretError("secret_undecryptable", f"cannot unwrap the tenant keyset: {e}") from None


def _info(handle: tink.KeysetHandle) -> tuple[int, int]:
    ks = handle.keyset_info()
    return ks.primary_key_id, len(ks.key_info)


async def _row(conn, tenant_id: UUID | str, lock: bool = False) -> dict | None:
    return await (await conn.execute(
        "SELECT wrapped_keyset, kek_uri FROM tenant_keyset WHERE tenant_id = %s" + (" FOR UPDATE" if lock else ""),
        (tenant_id,))).fetchone()


async def _keyset(tenant_id: UUID | str, create: bool) -> _Entry | None:
    key = str(tenant_id)
    hit = _cache.get(key)
    if hit and hit.expires > time.monotonic():
        return hit
    async with _locks.setdefault(key, asyncio.Lock()):
        hit = _cache.get(key)
        if hit and hit.expires > time.monotonic():
            return hit
        async with db.system_conn() as conn:
            row = await _row(conn, tenant_id)
            if row is None:
                if not create:
                    return None
                uri = current_kek_uri()
                kek = await asyncio.to_thread(_kek, uri)
                handle = tink.new_keyset_handle(aead.aead_key_templates.AES256_GCM)
                blob = await asyncio.to_thread(_wrap, handle, tenant_id, kek)
                pid, n = _info(handle)
                await conn.execute(
                    "INSERT INTO tenant_keyset (tenant_id, wrapped_keyset, kek_uri, primary_key_id, key_count) "
                    "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (tenant_id) DO NOTHING", (tenant_id, blob, uri, pid, n))
                row = await _row(conn, tenant_id)
        kek = await asyncio.to_thread(_kek, row["kek_uri"])
        handle = await asyncio.to_thread(_unwrap, bytes(row["wrapped_keyset"]), tenant_id, kek)
        entry = _Entry(handle, handle.primitive(aead.Aead), row["kek_uri"],
                       time.monotonic() + settings().dek_cache_ttl_s)
        _cache[key] = entry
        return entry


def is_envelope(token: str) -> bool:
    return token.startswith(PREFIX)


async def encrypt(tenant_id: UUID | str, plaintext: str, purpose: str) -> str:
    entry = await _keyset(tenant_id, create=True)
    assert entry is not None
    ct = entry.primitive.encrypt(plaintext.encode(), _aad(tenant_id, purpose))
    return PREFIX + base64.urlsafe_b64encode(ct).decode()


async def decrypt(tenant_id: UUID | str, token: str, purpose: str) -> str:
    """Decrypt a stored value: the envelope format, or a legacy Fernet token (read-only fallback)."""
    if not is_envelope(token):
        try:
            return legacy.decrypt(tenant_id, token)
        except legacy.LegacyError as e:
            raise SecretError(e.code, e.message) from None
    entry = await _keyset(tenant_id, create=False)
    if entry is None:
        raise SecretError("secret_undecryptable", "this workspace has no data key (it was shredded or never made)")
    try:
        ct = base64.urlsafe_b64decode(token[len(PREFIX):].encode())
        return entry.primitive.decrypt(ct, _aad(tenant_id, purpose)).decode()
    except (ValueError, tink.TinkError):
        raise SecretError("secret_undecryptable",
                          "the stored secret cannot be decrypted with this workspace's data keys") from None


async def needs_reencrypt(tenant_id: UUID | str, token: str) -> bool:
    """Legacy format, or not under the tenant's current primary data key."""
    if not is_envelope(token):
        return True
    entry = await _keyset(tenant_id, create=False)
    if entry is None:
        return False  # nothing can open it; reencrypt reports it as undecryptable instead
    try:
        key_id = int.from_bytes(base64.urlsafe_b64decode(token[len(PREFIX):].encode())[1:5], "big")
    except ValueError:
        return False
    return key_id != entry.handle.keyset_info().primary_key_id


# ---------------------------------------------------------------- rotation, rewrap, shred

async def rotate_dek(tenant_id: UUID | str) -> dict:
    """Add a fresh data key to the tenant keyset and make it primary. Existing ciphertexts keep working."""
    async with db.system_conn() as conn:
        row = await _row(conn, tenant_id, lock=True)
        if row is None:
            raise SecretError("secret_undecryptable", "this workspace has no data key yet")
        kek = await asyncio.to_thread(_kek, row["kek_uri"])
        handle = await asyncio.to_thread(_unwrap, bytes(row["wrapped_keyset"]), tenant_id, kek)
        ks = insecure.to_proto_keyset(handle, secret_key_access.TOKEN)
        fresh = insecure.to_proto_keyset(tink.new_keyset_handle(aead.aead_key_templates.AES256_GCM),
                                         secret_key_access.TOKEN).key[0]
        while any(k.key_id == fresh.key_id for k in ks.key):
            fresh = insecure.to_proto_keyset(tink.new_keyset_handle(aead.aead_key_templates.AES256_GCM),
                                             secret_key_access.TOKEN).key[0]
        ks.key.append(fresh)
        ks.primary_key_id = fresh.key_id
        new = insecure.from_proto_keyset(ks, secret_key_access.TOKEN)
        cur = current_kek_uri()
        cur_kek = kek if cur == row["kek_uri"] else await asyncio.to_thread(_kek, cur)
        blob = await asyncio.to_thread(_wrap, new, tenant_id, cur_kek)
        pid, n = _info(new)
        await conn.execute(
            "UPDATE tenant_keyset SET wrapped_keyset = %s, kek_uri = %s, primary_key_id = %s, key_count = %s, "
            "rotated_at = now() WHERE tenant_id = %s", (blob, cur, pid, n, tenant_id))
    invalidate(tenant_id)
    return {"tenant_id": str(tenant_id), "primary_key_id": pid, "keys": n}


async def drop_old_deks(tenant_id: UUID | str) -> dict:
    """Remove every non-primary data key. Run only after `secrets reencrypt` moved all values to the primary key:
    anything still under an old key becomes undecryptable."""
    async with db.system_conn() as conn:
        row = await _row(conn, tenant_id, lock=True)
        if row is None:
            return {"tenant_id": str(tenant_id), "removed": 0}
        kek = await asyncio.to_thread(_kek, row["kek_uri"])
        handle = await asyncio.to_thread(_unwrap, bytes(row["wrapped_keyset"]), tenant_id, kek)
        ks = insecure.to_proto_keyset(handle, secret_key_access.TOKEN)
        keep = [k for k in ks.key if k.key_id == ks.primary_key_id]
        removed = len(ks.key) - len(keep)
        del ks.key[:]
        ks.key.extend(keep)
        new = insecure.from_proto_keyset(ks, secret_key_access.TOKEN)
        blob = await asyncio.to_thread(_wrap, new, tenant_id, kek)
        await conn.execute("UPDATE tenant_keyset SET wrapped_keyset = %s, key_count = 1 WHERE tenant_id = %s",
                           (blob, tenant_id))
    invalidate(tenant_id)
    return {"tenant_id": str(tenant_id), "removed": removed}


async def rewrap_all(force: bool = False) -> dict:
    """Re-wrap every tenant keyset under the current KEK (KEK rotation). With the local KEK, a rotated keyset file
    keeps the same URI, so pass force=True to re-wrap under its new primary key. Idempotent; the data keys and
    every stored ciphertext are unchanged."""
    cur = current_kek_uri()
    cur_kek = await asyncio.to_thread(_kek, cur)
    done = skipped = 0
    failed: list[str] = []
    async with db.system_conn() as conn:
        ids = [r["tenant_id"] for r in await (await conn.execute(
            "SELECT tenant_id FROM tenant_keyset" + ("" if force else " WHERE kek_uri <> %s") + " ORDER BY tenant_id",
            () if force else (cur,))).fetchall()]
    for tid in ids:
        try:
            async with db.system_conn() as conn:
                row = await _row(conn, tid, lock=True)
                if row is None or (row["kek_uri"] == cur and not force):
                    skipped += 1
                    continue
                old = cur_kek if row["kek_uri"] == cur else await asyncio.to_thread(_kek, row["kek_uri"])
                handle = await asyncio.to_thread(_unwrap, bytes(row["wrapped_keyset"]), tid, old)
                blob = await asyncio.to_thread(_wrap, handle, tid, cur_kek)
                await conn.execute("UPDATE tenant_keyset SET wrapped_keyset = %s, kek_uri = %s, rewrapped_at = now() "
                                   "WHERE tenant_id = %s", (blob, cur, tid))
            done += 1
        except SecretError as e:
            failed.append(f"{tid}: {e.message}")
    invalidate()
    return {"kek_uri": cur, "rewrapped": done, "skipped": skipped, "failed": failed}


async def shred(tenant_id: UUID | str) -> bool:
    """Crypto-shred: delete the tenant keyset. Irreversible; every secret of the tenant becomes unreadable."""
    async with db.system_conn() as conn:
        cur = await conn.execute("DELETE FROM tenant_keyset WHERE tenant_id = %s", (tenant_id,))
        n = cur.rowcount
    invalidate(tenant_id)
    return bool(n)


async def status() -> dict:
    async with db.system_conn() as conn:
        rows = await (await conn.execute(
            "SELECT kek_uri, count(*) AS tenants, sum(key_count) AS keys FROM tenant_keyset GROUP BY kek_uri")).fetchall()
    return {"kek_uri": current_kek_uri(), "accepted": accepted_kek_uris(), "configured": configured(),
            "keysets": [{"kek_uri": r["kek_uri"], "tenants": r["tenants"], "keys": int(r["keys"])} for r in rows]}
