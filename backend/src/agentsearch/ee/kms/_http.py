"""Shared HTTP plumbing for the KMS plugins: one sync httpx client policy and error wrapping.

TLS verification is always on; AS_TLS_CA_FILE adds a private CA bundle. Tests inject a transport either per plugin
(`client=` constructor kwarg) or globally by setting `TRANSPORT` (so `kek_for(uri)` builds mock-backed plugins).
"""
from __future__ import annotations

import base64
import os

import httpx

from agentsearch.crypto.kms import KmsError

TIMEOUT = 10.0
TRANSPORT: httpx.BaseTransport | None = None  # test hook


def new_client(client: httpx.Client | None = None) -> httpx.Client:
    if client is not None:
        return client
    ca = os.environ.get("AS_TLS_CA_FILE", "").strip()
    return httpx.Client(timeout=TIMEOUT, verify=ca or True, transport=TRANSPORT, follow_redirects=False)


def post(client: httpx.Client, what: str, url: str, **kw) -> httpx.Response:
    """POST and return a 2xx response, else raise KmsError naming only the service and status (never the body)."""
    try:
        r = client.post(url, **kw)
    except httpx.HTTPError as e:
        raise KmsError(f"{what}: request failed ({type(e).__name__})") from None
    if r.status_code // 100 != 2:
        raise KmsError(f"{what}: HTTP {r.status_code}")
    return r


def json_field(r: httpx.Response, what: str, *path: str) -> str:
    """Pull a string out of a JSON response, with a body-free error."""
    try:
        v = r.json()
        for p in path:
            v = v[p]
        if not isinstance(v, str):
            raise TypeError
        return v
    except (ValueError, KeyError, TypeError):
        raise KmsError(f"{what}: unexpected response shape") from None


def expires_in(r: httpx.Response, default: float = 300.0) -> float:
    try:
        return float(r.json().get("expires_in", default))
    except (ValueError, TypeError, AttributeError):
        return default


def b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


def unb64(s: str, what: str) -> bytes:
    try:
        return base64.b64decode(s, validate=True)
    except ValueError:
        raise KmsError(f"{what}: response is not valid base64") from None


def b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def unb64url(s: str, what: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))
    except ValueError:
        raise KmsError(f"{what}: response is not valid base64url") from None
