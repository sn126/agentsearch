"""Google Cloud KMS KEK: `gcp-kms://projects/<p>/locations/<l>/keyRings/<r>/cryptoKeys/<k>` (REST encrypt / decrypt).

Auth: a service-account JSON file (GOOGLE_APPLICATION_CREDENTIALS) is turned into a signed RS256 JWT and exchanged
at its token_uri (default https://oauth2.googleapis.com/token) for a bearer token, cached until near expiry; or set
AS_KMS_GCP_ACCESS_TOKEN to supply a ready token (tests, workload-identity sidecars). The associated data is sent as
additionalAuthenticatedData, so Cloud KMS enforces it. Metadata-server credentials are not implemented.
AS_KMS_GCP_ENDPOINT overrides https://cloudkms.googleapis.com (Private Service Connect, tests).
"""
from __future__ import annotations

import json
import os
import re
import threading
import time

import httpx
import jwt

from agentsearch.crypto import kms
from agentsearch.crypto.kms import KmsError
from agentsearch.ee.kms import _http

_NAME = re.compile(r"^projects/[^/]+/locations/[^/]+/keyRings/[^/]+/cryptoKeys/[^/]+$")
_SCOPE = "https://www.googleapis.com/auth/cloudkms"


class GcpKmsKek:
    def __init__(self, uri: str, client: httpx.Client | None = None):
        self.uri = uri
        self._name = uri.partition("://")[2]
        if not _NAME.match(self._name):
            raise KmsError("malformed GCP KMS URI (want gcp-kms://projects/<p>/locations/<l>/keyRings/<r>/"
                           f"cryptoKeys/<k>): {uri!r}")
        self._base = (os.environ.get("AS_KMS_GCP_ENDPOINT", "").strip().rstrip("/")
                      or "https://cloudkms.googleapis.com")
        self._client = _http.new_client(client)
        self._token: tuple[str, float] | None = None
        self._lock = threading.Lock()

    def _bearer(self) -> str:
        fixed = os.environ.get("AS_KMS_GCP_ACCESS_TOKEN", "").strip()
        if fixed:
            return fixed
        with self._lock:
            if self._token and self._token[1] > time.monotonic():
                return self._token[0]
            path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
            if not path:
                raise KmsError("GCP credentials missing: set GOOGLE_APPLICATION_CREDENTIALS (or "
                               "AS_KMS_GCP_ACCESS_TOKEN)")
            try:
                with open(path) as f:
                    sa = json.load(f)
                token_uri = sa.get("token_uri") or "https://oauth2.googleapis.com/token"
                now = int(time.time())
                assertion = jwt.encode({"iss": sa["client_email"], "scope": _SCOPE, "aud": token_uri, "iat": now,
                                        "exp": now + 3600}, sa["private_key"], algorithm="RS256")
            except (OSError, ValueError, KeyError, TypeError, AttributeError, jwt.PyJWTError):
                raise KmsError("GOOGLE_APPLICATION_CREDENTIALS is not a usable service-account JSON file") from None
            r = _http.post(self._client, "GCP token", token_uri,
                           data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion})
            tok = _http.json_field(r, "GCP token", "access_token")
            self._token = (tok, time.monotonic() + max(_http.expires_in(r) - 60, 0))
            return tok

    def _op(self, op: str, body: dict, field: str) -> bytes:
        r = _http.post(self._client, f"GCP KMS {op}", f"{self._base}/v1/{self._name}:{op}", json=body,
                       headers={"Authorization": f"Bearer {self._bearer()}"})
        return _http.unb64(_http.json_field(r, f"GCP KMS {op}", field), f"GCP KMS {op}")

    def encrypt(self, plaintext: bytes, associated_data: bytes) -> bytes:
        return self._op("encrypt", {"plaintext": _http.b64(plaintext),
                                    "additionalAuthenticatedData": _http.b64(associated_data)}, "ciphertext")

    def decrypt(self, ciphertext: bytes, associated_data: bytes) -> bytes:
        return self._op("decrypt", {"ciphertext": _http.b64(ciphertext),
                                    "additionalAuthenticatedData": _http.b64(associated_data)}, "plaintext")


kms.register("gcp-kms", GcpKmsKek)
