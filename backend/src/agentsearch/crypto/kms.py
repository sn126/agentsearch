"""Key-encryption keys (KEKs) behind a small plugin interface.

A KEK only ever wraps and unwraps a tenant's data-key keyset (crypto/envelope.py); application secrets are encrypted
with the tenant data keys, never with the KEK. A KEK is named by a URI whose scheme selects the plugin:

  local://<name>                    core: a Tink AEAD keyset held by the deployment (file or env), see LocalKek
  aws-kms://arn:aws:kms:...         ee/: AWS KMS Encrypt/Decrypt
  azure-kv://<vault host>/keys/<name>[/<version>]   ee/: Azure Key Vault wrapKey/unwrapKey
  gcp-kms://projects/.../cryptoKeys/<key>           ee/: Cloud KMS encrypt/decrypt
  openbao://<host[:port]>/<mount>/keys/<name>       ee/: OpenBao / Vault transit encrypt/decrypt
  pkcs11:<token label>/<key label>  ee/: an HSM through PKCS#11 (CKM_AES_GCM)

Plugins implement `Kek` (synchronous: it is called only when a tenant keyset is not in the in-process cache, from a
worker thread) and register a factory for their scheme with `register(scheme, factory)`. The commercial plugins live
in `agentsearch.ee.kms`, which registers itself on import; `kek_for(uri)` imports it on demand, so the Apache-2.0
core never imports ee/ code directly and works on its own with `local://`.
"""
from __future__ import annotations

import base64
import importlib
import json
import os
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Protocol, runtime_checkable

import tink
from tink import _insecure_keyset_handle as insecure
from tink import aead, json_proto_keyset_format, secret_key_access

from agentsearch.config import settings

aead.register()


class KmsError(RuntimeError):
    """A KEK could not be built or used (configuration, permissions, network). The message never contains key
    material."""


@runtime_checkable
class Kek(Protocol):
    """One key-encryption key. `uri` is stored next to every keyset it wraps, so it must be stable for the key (a
    cloud KMS key id/ARN, not a version-less alias that may later point elsewhere, unless the KMS resolves versions
    itself as AWS and GCP do)."""

    uri: str

    def encrypt(self, plaintext: bytes, associated_data: bytes) -> bytes: ...

    def decrypt(self, ciphertext: bytes, associated_data: bytes) -> bytes: ...


Factory = Callable[[str], Kek]
_factories: dict[str, Factory] = {}
EE_MODULE = "agentsearch.ee.kms"


def register(scheme: str, factory: Factory) -> None:
    _factories[scheme] = factory


def scheme_of(uri: str) -> str:
    if uri.startswith("pkcs11:"):
        return "pkcs11"
    head, sep, _ = uri.partition("://")
    if not sep or not head:
        raise KmsError(f"KEK URI must look like <scheme>://...: {uri!r}")
    return head


def kek_for(uri: str) -> Kek:
    scheme = scheme_of(uri)
    if scheme not in _factories:
        try:
            importlib.import_module(EE_MODULE)
        except ModuleNotFoundError as e:
            if e.name not in (EE_MODULE, "agentsearch.ee"):
                raise
        if scheme not in _factories:
            raise KmsError(f"no KMS plugin for {scheme!r} (the cloud and HSM plugins are in the ee/ pack)")
    return _factories[scheme](uri)


def tink_aead(kek: Kek) -> aead.Aead:
    """Adapt a Kek to Tink's Aead interface (proto_keyset_format.serialize_encrypted takes one)."""

    class _Adapter(aead.Aead):
        def encrypt(self, plaintext: bytes, associated_data: bytes) -> bytes:
            return kek.encrypt(plaintext, associated_data)

        def decrypt(self, ciphertext: bytes, associated_data: bytes) -> bytes:
            return kek.decrypt(ciphertext, associated_data)

    return _Adapter()


# ---------------------------------------------------------------- local KEK (core)

def new_local_keyset_json() -> str:
    """A fresh AES256-GCM Tink keyset in Tink's JSON format (secret: write it to a 0600 file, never log it)."""
    h = tink.new_keyset_handle(aead.aead_key_templates.AES256_GCM)
    return json_proto_keyset_format.serialize(h, secret_key_access.TOKEN)


def rotate_local_keyset_json(keyset_json: str) -> tuple[str, int]:
    """Add a new AES256-GCM key and make it primary; older keys stay so existing wraps still open. -> (json, new id)"""
    ks = insecure.to_proto_keyset(json_proto_keyset_format.parse(keyset_json, secret_key_access.TOKEN),
                                  secret_key_access.TOKEN)
    fresh = insecure.to_proto_keyset(tink.new_keyset_handle(aead.aead_key_templates.AES256_GCM),
                                     secret_key_access.TOKEN).key[0]
    while any(k.key_id == fresh.key_id for k in ks.key):  # 32-bit ids: vanishingly rare, but cheap to rule out
        fresh = insecure.to_proto_keyset(tink.new_keyset_handle(aead.aead_key_templates.AES256_GCM),
                                         secret_key_access.TOKEN).key[0]
    ks.key.append(fresh)
    ks.primary_key_id = fresh.key_id
    h = insecure.from_proto_keyset(ks, secret_key_access.TOKEN)
    return json_proto_keyset_format.serialize(h, secret_key_access.TOKEN), fresh.key_id


def drop_local_keys(keyset_json: str, keep_primary_only: bool = True) -> tuple[str, int]:
    """Remove every non-primary key (after a rewrap nothing needs them). -> (json, keys removed)"""
    ks = insecure.to_proto_keyset(json_proto_keyset_format.parse(keyset_json, secret_key_access.TOKEN),
                                  secret_key_access.TOKEN)
    keep = [k for k in ks.key if k.key_id == ks.primary_key_id] if keep_primary_only else list(ks.key)
    removed = len(ks.key) - len(keep)
    del ks.key[:]
    ks.key.extend(keep)
    h = insecure.from_proto_keyset(ks, secret_key_access.TOKEN)
    return json_proto_keyset_format.serialize(h, secret_key_access.TOKEN), removed


def write_secret_file(path: Path, content: str) -> None:
    """Write a secret file with mode 0600 (created that way, so it is never briefly world-readable)."""
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, stat.S_IRUSR | stat.S_IWUSR)
    with os.fdopen(fd, "w") as f:
        f.write(content)
    os.replace(tmp, path)


def _local_keyset_json() -> str:
    s = settings()
    if s.kms_local_keyset_file:
        try:
            return Path(s.kms_local_keyset_file).read_text()
        except OSError as e:
            raise KmsError(f"cannot read AS_KMS_LOCAL_KEYSET_FILE ({e.strerror})") from None
    raw = (s.kms_local_keyset or "").strip()
    if not raw:
        raise KmsError("the local KEK is not configured: set AS_KMS_LOCAL_KEYSET_FILE (or AS_KMS_LOCAL_KEYSET); "
                       "generate one with `agentsearch keys kek-generate --out <file>`")
    if raw.startswith("{"):
        return raw
    try:
        return base64.b64decode(raw).decode()
    except ValueError:
        raise KmsError("AS_KMS_LOCAL_KEYSET is neither Tink keyset JSON nor its base64") from None


class LocalKek:
    """A Tink AES256-GCM keyset held by the deployment (AS_KMS_LOCAL_KEYSET_FILE, or AS_KMS_LOCAL_KEYSET as JSON or
    base64 JSON). Rotation adds a key to the same keyset (`keys kek-rotate`), so the URI stays `local://<name>`
    and Tink picks the key from the ciphertext prefix. Protects tenant keysets about as well as the file does: use a
    real KMS (ee/) where the threat model includes someone reading the host's disk."""

    def __init__(self, uri: str):
        self.uri = uri
        try:
            h = json_proto_keyset_format.parse(_local_keyset_json(), secret_key_access.TOKEN)
            self._aead = h.primitive(aead.Aead)
        except tink.TinkError:
            raise KmsError("the local KEK keyset is not a valid Tink AEAD keyset") from None
        except (ValueError, json.JSONDecodeError):
            raise KmsError("the local KEK keyset is not valid Tink keyset JSON") from None

    def encrypt(self, plaintext: bytes, associated_data: bytes) -> bytes:
        return self._aead.encrypt(plaintext, associated_data)

    def decrypt(self, ciphertext: bytes, associated_data: bytes) -> bytes:
        try:
            return self._aead.decrypt(ciphertext, associated_data)
        except tink.TinkError:
            raise KmsError(f"{self.uri} cannot unwrap this keyset (wrong KEK, or the key was removed)") from None


register("local", LocalKek)
