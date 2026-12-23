"""Credentials of a tenant's directory source -> a DirectorySource client.

Config (stored in directory_source.config; secret values sealed with the connector secrets mechanism,
connectors/secrets.py):
  entra   {"azure_tenant": "<directory id>", "client_id": "...", "client_secret": <secret>}
          client-credentials flow; the app needs User.Read.All and GroupMember.Read.All (admin consent).
  google  {"service_account_json": <secret>, "admin_email": "admin@corp.example", "customer": "my_customer"}
          service account with domain-wide delegation, impersonating `admin_email`, scopes in google.SCOPES.

Nothing here runs against the live providers in tests: they pass a `factory` (see workflows.directory_sync).
"""
from __future__ import annotations

import json
import time
from collections.abc import Awaitable, Callable

import httpx
import jwt

from agentsearch.identity.directory import DirectorySource
from agentsearch.identity.directory.entra import EntraDirectory
from agentsearch.identity.directory.google import SCOPES, GoogleDirectory

SECRET_KEYS = frozenset({"service_account_json", "client_secret"})
REQUIRED = {"entra": ("azure_tenant", "client_id", "client_secret"),
            "google": ("service_account_json", "admin_email")}
SKEW_S = 60


class ConfigError(ValueError):
    """The stored directory configuration cannot produce a client (missing field, bad key)."""


def check_config(source: str, cfg: dict) -> None:
    if source not in REQUIRED:
        raise ConfigError(f"unknown directory source {source!r} (expected entra or google)")
    missing = [k for k in REQUIRED[source] if not cfg.get(k)]
    if missing:
        raise ConfigError(f"{source} directory config is missing: {', '.join(missing)}")


class _Cached:
    def __init__(self, fetch: Callable[[], Awaitable[tuple[str, float]]]):
        self.fetch, self.token, self.exp = fetch, "", 0.0

    async def __call__(self) -> str:
        if not self.token or time.time() > self.exp - SKEW_S:
            self.token, ttl = await self.fetch()
            self.exp = time.time() + ttl
        return self.token


def entra_token(client: httpx.AsyncClient, cfg: dict) -> Callable[[], Awaitable[str]]:
    async def fetch() -> tuple[str, float]:
        r = await client.post(f"https://login.microsoftonline.com/{cfg['azure_tenant']}/oauth2/v2.0/token",
                              data={"grant_type": "client_credentials", "client_id": cfg["client_id"],
                                    "client_secret": cfg["client_secret"],
                                    "scope": "https://graph.microsoft.com/.default"})
        r.raise_for_status()
        b = r.json()
        return b["access_token"], float(b.get("expires_in", 3600))
    return _Cached(fetch)


def google_token(client: httpx.AsyncClient, cfg: dict) -> Callable[[], Awaitable[str]]:
    sa = cfg["service_account_json"]
    try:
        sa = json.loads(sa) if isinstance(sa, str) else sa
        key, iss = sa["private_key"], sa["client_email"]
    except (ValueError, KeyError, TypeError):
        raise ConfigError("google service_account_json is not a service account key") from None
    uri = sa.get("token_uri") or "https://oauth2.googleapis.com/token"

    async def fetch() -> tuple[str, float]:
        now = int(time.time())
        assertion = jwt.encode({"iss": iss, "sub": cfg["admin_email"], "scope": " ".join(SCOPES), "aud": uri,
                                "iat": now, "exp": now + 3600}, key, algorithm="RS256")
        r = await client.post(uri, data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                                         "assertion": assertion})
        r.raise_for_status()
        b = r.json()
        return b["access_token"], float(b.get("expires_in", 3600))
    return _Cached(fetch)


def build_source(source: str, cfg: dict, client: httpx.AsyncClient) -> DirectorySource:
    """The live client for a plaintext (unsealed) config."""
    check_config(source, cfg)
    if source == "entra":
        return EntraDirectory(client, entra_token(client, cfg))
    return GoogleDirectory(client, google_token(client, cfg), customer=cfg.get("customer") or "my_customer")
