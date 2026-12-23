"""Microsoft Graph and SharePoint REST access for the SharePoint/OneDrive connector.

Auth: app-only (client credentials) through MSAL for Python, with a client secret or a certificate (PEM with the
private key and the certificate). SharePoint REST (site-group membership) accepts only certificate-based app-only
tokens; with a secret the connector runs without site-group expansion (diagnose says so).

Throttling: 429 and 503 (and 504) are retried after Retry-After (seconds), or with exponential backoff when the
header is missing, at most MAX_RETRIES times and MAX_WAIT_S in total per request; then Throttled is raised and the
sync batch fails, to be retried by the task substrate from the last checkpoint. `$batch` sub-requests that come back
429 are retried the same way. Every wait is counted in `stats["throttled"]` / `stats["throttle_wait_ms"]`.

Endpoints are fixed per national cloud (`cloud`: global | usgov | usgov-dod | china). Tests point the connector at a
fake server with `_graph_base` / `_login_base`, honoured only when AS_CONNECTOR_FIXTURES=1 (otherwise an admin could
send the app's credentials to an arbitrary host).
"""
from __future__ import annotations

import base64
import hashlib
import os
import random
import time
from collections.abc import Iterator
from typing import Any
from urllib.parse import urlparse

import httpx

FIXTURE_ENV = "AS_CONNECTOR_FIXTURES"
CLOUDS = {
    "global": ("https://graph.microsoft.com/v1.0", "https://login.microsoftonline.com"),
    "usgov": ("https://graph.microsoft.us/v1.0", "https://login.microsoftonline.us"),
    "usgov-dod": ("https://dod-graph.microsoft.us/v1.0", "https://login.microsoftonline.us"),
    "china": ("https://microsoftgraph.chinacloudapi.cn/v1.0", "https://login.chinacloudapi.cn"),
}
MAX_RETRIES = 6
MAX_WAIT_S = 180.0
BATCH_MAX = 20  # Graph JSON batching limit
RETRY_STATUS = (429, 503, 504)

# Overridable in tests: transport for every HTTP call (Graph, SharePoint REST, MSAL token requests).
_transport: httpx.BaseTransport | None = None
_sleep = time.sleep


class GraphError(Exception):
    def __init__(self, status: int, code: str, message: str, url: str = ""):
        super().__init__(f"HTTP {status} {code}: {message}"[:400])
        self.status, self.code, self.message, self.url = status, code, message, url


class Throttled(GraphError):
    pass


class AuthError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}"[:400])
        self.code, self.message = code, message


def endpoints(config: dict) -> tuple[str, str]:
    graph, login = CLOUDS.get(str(config.get("cloud") or "global"), CLOUDS["global"])
    if os.environ.get(FIXTURE_ENV) == "1":
        graph = config.get("_graph_base") or graph
        login = config.get("_login_base") or login
    return graph.rstrip("/"), login.rstrip("/")


def error_of(r: httpx.Response) -> tuple[str, str]:
    try:
        body = r.json()
    except ValueError:
        return "", r.text[:300]
    err = body.get("error") if isinstance(body, dict) else None
    if isinstance(err, dict):
        return str(err.get("code") or ""), str(err.get("message") or "")
    if isinstance(err, str):  # OAuth / SharePoint REST shapes
        return err, str(body.get("error_description") or "")
    if isinstance(body, dict) and isinstance(body.get("odata.error"), dict):
        e = body["odata.error"]
        return str(e.get("code") or ""), str((e.get("message") or {}).get("value") or "")
    return "", r.text[:300]


def retry_after(headers: Any, attempt: int) -> float:
    v = None
    try:
        v = headers.get("Retry-After") or headers.get("retry-after")
    except AttributeError:
        pass
    if v is not None:
        try:
            return max(0.0, min(float(v), 120.0))
        except ValueError:
            pass
    return min(60.0, (2 ** attempt) * 0.5 + random.random() * 0.25)


# ------------------------------------------------------------------------------------------------ certificates
def load_certificate(pem: str, validate: bool = True) -> dict:
    """PEM text holding a private key and its certificate -> MSAL client_credential dict. `validate` parses the
    private key too (about 30 ms for RSA-2048; MSAL parses it again, so the sync path skips it)."""
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization

    data = pem.encode() if isinstance(pem, str) else pem
    try:
        cert = x509.load_pem_x509_certificate(data)
    except ValueError:
        raise ValueError("no certificate (-----BEGIN CERTIFICATE-----) in the PEM") from None
    key = None
    for marker in (b"-----BEGIN PRIVATE KEY-----", b"-----BEGIN RSA PRIVATE KEY-----",
                   b"-----BEGIN ENCRYPTED PRIVATE KEY-----"):
        if marker in data:
            key = data[data.index(marker):]
            end = key.index(b"-----END", 10)
            key = key[:key.index(b"-----", end + 8) + 5]
            break
    if key is None:
        raise ValueError("no private key (-----BEGIN PRIVATE KEY-----) in the PEM")
    if validate:
        serialization.load_pem_private_key(key, password=None)  # raises on a bad / encrypted key
    der = cert.public_bytes(serialization.Encoding.DER)
    return {"private_key": key.decode(), "thumbprint": hashlib.sha1(der).hexdigest(),
            "thumbprint_sha256": hashlib.sha256(der).hexdigest(),
            "public_certificate": cert.public_bytes(serialization.Encoding.PEM).decode()}


def cert_thumbprint(pem: str) -> str:
    """Base64 SHA-1 thumbprint as Entra shows it (hex upper-case)."""
    return load_certificate(pem)["thumbprint"].upper()


# ------------------------------------------------------------------------------------------------ MSAL glue
class _MsalHttp:
    """The requests-like client MSAL expects, on httpx (so tests can route token requests to a fake server)."""

    def __init__(self, client: httpx.Client, login_base: str):
        self.c, self.login_base = client, login_base

    def _url(self, url: str) -> str:
        for real in {v[1] for v in CLOUDS.values()}:
            if url.startswith(real) and self.login_base != real:
                return self.login_base + url[len(real):]
        return url

    def post(self, url, params=None, data=None, headers=None, **_kw):
        if isinstance(data, dict):  # requests sends bytes form values as-is (MSAL's client assertion is bytes)
            data = {k: v.decode() if isinstance(v, bytes) else v for k, v in data.items()}
        return self.c.post(self._url(url), params=params, data=data, headers=headers)

    def get(self, url, params=None, headers=None, **_kw):
        return self.c.get(self._url(url), params=params, headers=headers)

    def close(self):
        pass


class Graph:
    def __init__(self, config: dict, client: httpx.Client | None = None, stats: dict | None = None):
        self.config = config
        self.base, self.login_base = endpoints(config)
        self.c = client or httpx.Client(timeout=120, transport=_transport, follow_redirects=True)
        self.stats = stats if stats is not None else {}
        self.tenant = str(config.get("tenant_id") or "").strip()
        self.client_id = str(config.get("client_id") or "").strip()
        self.cert = load_certificate(config["certificate_pem"], validate=False) if config.get("certificate_pem") \
            else None
        self._apps: dict[str, Any] = {}

    # ------------------------------------------------------------------ tokens
    def _app(self):
        import msal

        if "app" not in self._apps:
            cred: Any = str(self.config.get("client_secret") or "")
            if self.cert:
                cred = {k: self.cert[k] for k in ("private_key", "thumbprint")}
            # MSAL insists on the real https authority; _MsalHttp sends its requests to login_base (a fake in tests).
            real_login = CLOUDS.get(str(self.config.get("cloud") or "global"), CLOUDS["global"])[1]
            self._apps["app"] = msal.ConfidentialClientApplication(
                self.client_id, client_credential=cred, authority=f"{real_login}/{self.tenant}",
                http_client=_MsalHttp(self.c, self.login_base), instance_discovery=False)
        return self._apps["app"]

    def token(self, resource: str | None = None) -> str:
        scope = f"{resource.rstrip('/')}/.default" if resource else self._graph_scope()
        res = self._app().acquire_token_for_client(scopes=[scope])
        if "access_token" not in res:
            raise AuthError(str(res.get("error") or "token_error"), str(res.get("error_description") or ""))
        return res["access_token"]

    def _graph_scope(self) -> str:
        u = urlparse(CLOUDS.get(str(self.config.get("cloud") or "global"), CLOUDS["global"])[0])
        return f"{u.scheme}://{u.netloc}/.default"

    # ------------------------------------------------------------------ requests
    def url(self, path: str) -> str:
        return path if path.startswith("http") else f"{self.base}/{path.lstrip('/')}"

    def request(self, method: str, path: str, *, resource: str | None = None, **kw) -> httpx.Response:
        """One request with throttling retries; returns the final response (any status but 429/503/504)."""
        url = self.url(path)
        waited = 0.0
        for attempt in range(MAX_RETRIES + 1):
            headers = {"Authorization": f"Bearer {self.token(resource)}", **(kw.pop("headers", None) or {})}
            r = self.c.request(method, url, headers=headers, **kw)
            kw["headers"] = {k: v for k, v in headers.items() if k != "Authorization"}
            if r.status_code not in RETRY_STATUS:
                return r
            delay = retry_after(r.headers, attempt)
            if attempt == MAX_RETRIES or waited + delay > MAX_WAIT_S:
                code, msg = error_of(r)
                raise Throttled(r.status_code, code or "throttled", msg or "throttled", url)
            self.stats["throttled"] = self.stats.get("throttled", 0) + 1
            self.stats["throttle_wait_ms"] = self.stats.get("throttle_wait_ms", 0) + int(delay * 1000)
            waited += delay
            _sleep(delay)
        raise AssertionError("unreachable")

    def get_json(self, path: str, **kw) -> dict:
        r = self.request("GET", path, **kw)
        if r.status_code >= 400:
            code, msg = error_of(r)
            raise GraphError(r.status_code, code, msg, str(r.request.url))
        self.stats["graph_calls"] = self.stats.get("graph_calls", 0) + 1
        return r.json()

    def pages(self, path: str, **kw) -> Iterator[dict]:
        """Every item of a paged collection (follows @odata.nextLink)."""
        nxt: str | None = path
        while nxt:
            body = self.get_json(nxt, **kw)
            yield from body.get("value") or []
            nxt = body.get("@odata.nextLink")

    def batch(self, requests: list[tuple[str, str]], headers: dict | None = None) -> dict[str, tuple[int, Any]]:
        """GETs through JSON batching (POST /$batch, BATCH_MAX per call): {id: url} -> {id: (status, body)}.
        Throttled sub-requests are retried after the largest Retry-After among them."""
        out: dict[str, tuple[int, Any]] = {}
        todo = list(requests)
        waited, attempt = 0.0, 0
        while todo:
            again: list[tuple[str, str]] = []
            delay = 0.0
            for i in range(0, len(todo), BATCH_MAX):
                chunk = todo[i:i + BATCH_MAX]
                body = {"requests": [{"id": rid, "method": "GET", "url": url if url.startswith("/") else "/" + url,
                                      **({"headers": headers} if headers else {})} for rid, url in chunk]}
                r = self.request("POST", "$batch", json=body)
                if r.status_code >= 400:
                    code, msg = error_of(r)
                    raise GraphError(r.status_code, code, msg, "$batch")
                self.stats["graph_calls"] = self.stats.get("graph_calls", 0) + 1
                self.stats["batch_calls"] = self.stats.get("batch_calls", 0) + 1
                by_id = dict(chunk)
                for resp in r.json().get("responses") or []:
                    rid, st = str(resp.get("id")), int(resp.get("status") or 0)
                    if st in RETRY_STATUS:
                        again.append((rid, by_id[rid]))
                        delay = max(delay, retry_after(resp.get("headers") or {}, attempt))
                    else:
                        out[rid] = (st, resp.get("body"))
            if again:
                if attempt >= MAX_RETRIES or waited + delay > MAX_WAIT_S:
                    raise Throttled(429, "throttled", f"{len(again)} batched requests still throttled", "$batch")
                self.stats["throttled"] = self.stats.get("throttled", 0) + 1
                self.stats["throttle_wait_ms"] = self.stats.get("throttle_wait_ms", 0) + int(delay * 1000)
                waited += delay
                attempt += 1
                _sleep(delay)
            todo = again
        return out

    def download(self, path: str, limit: int) -> bytes:
        """Content of a driveItem (`/content` answers 302 to a pre-authenticated URL; followed). Raises
        extract.Skip past `limit` bytes."""
        from agentsearch_connectors import extract

        url = self.url(path)
        for attempt in range(MAX_RETRIES + 1):
            with self.c.stream("GET", url, headers={"Authorization": f"Bearer {self.token()}"}) as r:
                if r.status_code in RETRY_STATUS and attempt < MAX_RETRIES:
                    r.read()
                    delay = retry_after(r.headers, attempt)
                    self.stats["throttled"] = self.stats.get("throttled", 0) + 1
                    self.stats["throttle_wait_ms"] = self.stats.get("throttle_wait_ms", 0) + int(delay * 1000)
                    _sleep(delay)
                    continue
                if r.status_code >= 400:
                    r.read()
                    code, msg = error_of(r)
                    raise GraphError(r.status_code, code, msg, url)
                buf = bytearray()
                for chunk in r.iter_bytes():
                    buf += chunk
                    if len(buf) > limit:
                        raise extract.Skip("too_large", f"over {limit // (1024 * 1024)} MB")
                self.stats["downloaded"] = self.stats.get("downloaded", 0) + 1
                return bytes(buf)
        raise Throttled(429, "throttled", "download throttled", url)

    # ------------------------------------------------------------------ SharePoint REST
    def sp_rest(self, site_url: str, path: str) -> dict:
        """GET <site>/_api/<path> with an app-only SharePoint token (certificate credentials only)."""
        u = urlparse(site_url)
        resource = f"{u.scheme}://{u.netloc}"
        base = site_url
        if os.environ.get(FIXTURE_ENV) == "1" and self.config.get("_sharepoint_base"):
            base = self.config["_sharepoint_base"].rstrip("/") + u.path
        r = self.request("GET", f"{base.rstrip('/')}/_api/{path}", resource=resource,
                         headers={"Accept": "application/json;odata=nometadata"})
        if r.status_code >= 400:
            code, msg = error_of(r)
            raise GraphError(r.status_code, code, msg, path)
        self.stats["sp_rest_calls"] = self.stats.get("sp_rest_calls", 0) + 1
        return r.json()

    def close(self) -> None:
        self.c.close()


def b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()
