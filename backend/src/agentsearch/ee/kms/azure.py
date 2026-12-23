"""Azure Key Vault KEK: `azure-kv://<vault host>/keys/<name>[/<version>]` (wrapKey / unwrapKey, RSA-OAEP-256).

Auth: client-credentials flow from AZURE_TENANT_ID / AZURE_CLIENT_ID / AZURE_CLIENT_SECRET (scope
https://vault.azure.net/.default); the bearer token is cached until shortly before it expires. Managed identity
(IMDS / workload identity) is out of scope for now.

Associated data: Key Vault's RSA wrap has no AAD input, so it is bound in-band: the wrapped value is
sha256(aad) || plaintext and unwrap checks the prefix in constant time. RSA-OAEP-256 limits the payload (190 bytes
with a 2048-bit key, 32 of which are the prefix), enough for a keyset of a few AES keys; use a 3072/4096-bit key for
more. AS_KMS_AZURE_AUTHORITY overrides https://login.microsoftonline.com (sovereign clouds, tests).
"""
from __future__ import annotations

import hashlib
import hmac
import os
import threading
import time
from urllib.parse import urlsplit

import httpx

from agentsearch.crypto import kms
from agentsearch.crypto.kms import KmsError
from agentsearch.ee.kms import _http

API = "7.4"


class AzureKeyVaultKek:
    def __init__(self, uri: str, client: httpx.Client | None = None):
        self.uri = uri
        u = urlsplit(uri)
        segs = [s for s in u.path.split("/") if s]
        if u.scheme != "azure-kv" or not u.hostname or len(segs) not in (2, 3) or segs[0] != "keys":
            raise KmsError("malformed Azure Key Vault URI (want azure-kv://<vault host>/keys/<name>[/<version>]): "
                           f"{uri!r}")
        self._base = f"https://{u.netloc}/keys/" + "/".join(segs[1:])
        self._client = _http.new_client(client)
        self._token: tuple[str, float] | None = None
        self._lock = threading.Lock()

    def _bearer(self) -> str:
        with self._lock:
            if self._token and self._token[1] > time.monotonic():
                return self._token[0]
            env = {k: os.environ.get(k) for k in ("AZURE_TENANT_ID", "AZURE_CLIENT_ID", "AZURE_CLIENT_SECRET")}
            missing = [k for k, v in env.items() if not v]
            if missing:
                raise KmsError("Azure credentials missing: set " + ", ".join(missing))
            authority = os.environ.get("AS_KMS_AZURE_AUTHORITY", "").strip() or "https://login.microsoftonline.com"
            r = _http.post(self._client, "Azure token",
                           f"{authority.rstrip('/')}/{env['AZURE_TENANT_ID']}/oauth2/v2.0/token",
                           data={"grant_type": "client_credentials", "client_id": env["AZURE_CLIENT_ID"],
                                 "client_secret": env["AZURE_CLIENT_SECRET"],
                                 "scope": "https://vault.azure.net/.default"})
            tok = _http.json_field(r, "Azure token", "access_token")
            self._token = (tok, time.monotonic() + max(_http.expires_in(r) - 60, 0))
            return tok

    def _op(self, op: str, value: bytes) -> bytes:
        r = _http.post(self._client, f"Azure Key Vault {op}", f"{self._base}/{op}?api-version={API}",
                       json={"alg": "RSA-OAEP-256", "value": _http.b64url(value)},
                       headers={"Authorization": f"Bearer {self._bearer()}"})
        return _http.unb64url(_http.json_field(r, f"Azure Key Vault {op}", "value"), f"Azure Key Vault {op}")

    def encrypt(self, plaintext: bytes, associated_data: bytes) -> bytes:
        return self._op("wrapkey", hashlib.sha256(associated_data).digest() + plaintext)

    def decrypt(self, ciphertext: bytes, associated_data: bytes) -> bytes:
        out = self._op("unwrapkey", ciphertext)
        if not hmac.compare_digest(out[:32], hashlib.sha256(associated_data).digest()):
            raise KmsError(f"{self.uri}: associated data mismatch")
        return out[32:]


kms.register("azure-kv", AzureKeyVaultKek)
