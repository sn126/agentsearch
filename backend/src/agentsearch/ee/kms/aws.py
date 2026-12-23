"""AWS KMS KEK: `aws-kms://<key ARN or id>` (Encrypt / Decrypt over the JSON API, SigV4 signed locally, no boto3).

Config: credentials from AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY (/ AWS_SESSION_TOKEN); region from the ARN, else
AWS_REGION / AWS_DEFAULT_REGION; AS_KMS_AWS_ENDPOINT overrides the endpoint (VPC endpoint, tests). The associated data
travels as the encryption context {"aad": base64(aad)}, so KMS (and CloudTrail) enforce it. Instance-profile / IRSA
credential discovery is not implemented: export the env credentials (e.g. from a sidecar that refreshes them).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import os
from urllib.parse import parse_qsl, quote, urlsplit

import httpx

from agentsearch.crypto import kms
from agentsearch.crypto.kms import KmsError
from agentsearch.ee.kms import _http


def _hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def signing_key(secret: str, date: str, region: str, service: str) -> bytes:
    k = _hmac(("AWS4" + secret).encode(), date)
    for part in (region, service, "aws4_request"):
        k = _hmac(k, part)
    return k


def sigv4_headers(method: str, url: str, headers: dict[str, str], body: bytes, *, region: str, service: str,
                  access_key: str, secret_key: str, session_token: str | None = None,
                  now: dt.datetime | None = None) -> dict[str, str]:
    """Return `headers` plus host, x-amz-date, (x-amz-security-token) and Authorization (AWS Signature V4)."""
    now = now or dt.datetime.now(dt.UTC)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date = amz_date[:8]
    u = urlsplit(url)
    h = {k.lower(): v.strip() for k, v in headers.items()}
    h["host"] = u.netloc
    h["x-amz-date"] = amz_date
    if session_token:
        h["x-amz-security-token"] = session_token
    names = sorted(h)
    signed = ";".join(names)
    query = "&".join(f"{quote(k, safe='-_.~')}={quote(v, safe='-_.~')}"
                     for k, v in sorted(parse_qsl(u.query, keep_blank_values=True)))
    canonical = "\n".join([method, quote(u.path or "/", safe="/-_.~"), query,
                           "".join(f"{n}:{h[n]}\n" for n in names), signed, hashlib.sha256(body).hexdigest()])
    scope = f"{date}/{region}/{service}/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    sig = hmac.new(signing_key(secret_key, date, region, service), to_sign.encode(), hashlib.sha256).hexdigest()
    h["authorization"] = (f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, SignedHeaders={signed}, "
                          f"Signature={sig}")
    return h


class AwsKmsKek:
    def __init__(self, uri: str, client: httpx.Client | None = None):
        self.uri = uri
        self._key = uri.partition("://")[2]
        if not self._key or any(c.isspace() for c in self._key):
            raise KmsError(f"malformed AWS KMS URI (want aws-kms://<key arn or id>): {uri!r}")
        parts = self._key.split(":")
        if parts[0] == "arn":
            if len(parts) < 6 or parts[2] != "kms" or not parts[3]:
                raise KmsError(f"malformed AWS KMS key ARN in {uri!r}")
            region = parts[3]
        else:
            region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or ""
            if not region:
                raise KmsError("AWS region unknown: use a key ARN or set AWS_REGION")
        self._region = region
        self._endpoint = os.environ.get("AS_KMS_AWS_ENDPOINT", "").strip() or f"https://kms.{region}.amazonaws.com/"
        self._client = _http.new_client(client)

    def _call(self, target: str, payload: dict) -> httpx.Response:
        access, secret = os.environ.get("AWS_ACCESS_KEY_ID"), os.environ.get("AWS_SECRET_ACCESS_KEY")
        if not access or not secret:
            raise KmsError("AWS credentials missing: set AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY")
        body = json.dumps(payload, separators=(",", ":")).encode()
        headers = sigv4_headers(
            "POST", self._endpoint,
            {"Content-Type": "application/x-amz-json-1.1", "X-Amz-Target": f"TrentService.{target}"}, body,
            region=self._region, service="kms", access_key=access, secret_key=secret,
            session_token=os.environ.get("AWS_SESSION_TOKEN") or None)
        return _http.post(self._client, f"AWS KMS {target}", self._endpoint, content=body, headers=headers)

    def encrypt(self, plaintext: bytes, associated_data: bytes) -> bytes:
        r = self._call("Encrypt", {"KeyId": self._key, "Plaintext": _http.b64(plaintext),
                                   "EncryptionContext": {"aad": _http.b64(associated_data)}})
        return _http.unb64(_http.json_field(r, "AWS KMS Encrypt", "CiphertextBlob"), "AWS KMS Encrypt")

    def decrypt(self, ciphertext: bytes, associated_data: bytes) -> bytes:
        r = self._call("Decrypt", {"KeyId": self._key, "CiphertextBlob": _http.b64(ciphertext),
                                   "EncryptionContext": {"aad": _http.b64(associated_data)}})
        return _http.unb64(_http.json_field(r, "AWS KMS Decrypt", "Plaintext"), "AWS KMS Decrypt")


kms.register("aws-kms", AwsKmsKek)
