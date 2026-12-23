"""OpenBao / HashiCorp Vault transit KEK: `openbao://<host[:port]>/<mount>/keys/<name>` (alias scheme `vault://`).

https by default; `openbao+http://` (or `vault+http://`) is accepted only for loopback hosts (dev servers).
Config: token from BAO_TOKEN or VAULT_TOKEN, optional namespace from BAO_NAMESPACE. The ciphertext is the transit
string ("vault:v1:...") stored as UTF-8 bytes. The associated data is sent as `associated_data` (base64); transit
honours it only for AEAD keys, i.e. aes256-gcm96 (the default key type); create the key with that type.
"""
from __future__ import annotations

import ipaddress
import os
from urllib.parse import urlsplit

import httpx

from agentsearch.crypto import kms
from agentsearch.crypto.kms import KmsError
from agentsearch.ee.kms import _http

SCHEMES = ("openbao", "vault", "openbao+http", "vault+http")


def _loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class OpenBaoKek:
    def __init__(self, uri: str, client: httpx.Client | None = None):
        self.uri = uri
        u = urlsplit(uri)
        mount, sep, name = u.path.strip("/").rpartition("/keys/")
        if u.scheme not in SCHEMES or not u.hostname or not sep or not mount or not name or "/" in name:
            raise KmsError(f"malformed OpenBao URI (want openbao://<host[:port]>/<mount>/keys/<name>): {uri!r}")
        plain = u.scheme.endswith("+http")
        if plain and not _loopback(u.hostname):
            raise KmsError("plain-http OpenBao URIs are only allowed for loopback hosts")
        self._base = f"{'http' if plain else 'https'}://{u.netloc}/v1/{mount}"
        self._name = name
        self._client = _http.new_client(client)

    def _op(self, op: str, body: dict, field: str) -> str:
        token = os.environ.get("BAO_TOKEN") or os.environ.get("VAULT_TOKEN")
        if not token:
            raise KmsError("OpenBao token missing: set BAO_TOKEN (or VAULT_TOKEN)")
        headers = {"X-Vault-Token": token}
        if os.environ.get("BAO_NAMESPACE"):
            headers["X-Vault-Namespace"] = os.environ["BAO_NAMESPACE"]
        r = _http.post(self._client, f"OpenBao transit {op}", f"{self._base}/{op}/{self._name}", json=body,
                       headers=headers)
        return _http.json_field(r, f"OpenBao transit {op}", "data", field)

    def encrypt(self, plaintext: bytes, associated_data: bytes) -> bytes:
        body = {"plaintext": _http.b64(plaintext), "associated_data": _http.b64(associated_data)}
        return self._op("encrypt", body, "ciphertext").encode()

    def decrypt(self, ciphertext: bytes, associated_data: bytes) -> bytes:
        try:
            ct = ciphertext.decode()
        except UnicodeDecodeError:
            raise KmsError(f"{self.uri}: not an OpenBao transit ciphertext") from None
        body = {"ciphertext": ct, "associated_data": _http.b64(associated_data)}
        return _http.unb64(self._op("decrypt", body, "plaintext"), "OpenBao transit decrypt")


for _s in SCHEMES:
    kms.register(_s, OpenBaoKek)
