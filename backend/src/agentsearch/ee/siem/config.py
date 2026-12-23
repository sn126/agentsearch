"""SIEM export settings (env prefix AS_SIEM_). Secrets are read from env vars named in the config, never from it."""
import json
import os
from functools import lru_cache
from typing import Literal

from pydantic import BaseModel, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Sink(BaseModel):
    name: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,48}$")
    kind: Literal["webhook", "syslog", "sentinel"]
    # webhook
    url: str | None = None
    headers_env: str | None = None  # env var holding a JSON object of HTTP headers (tokens live there)
    # syslog
    host: str | None = None
    port: int | None = None
    transport: Literal["tcp", "tls", "udp"] = "tls"
    format: Literal["cef", "json"] = "cef"
    ca_file: str | None = None
    # sentinel (Azure Monitor Logs Ingestion API, DCR-based); the client secret comes from the env var named here
    dce_endpoint: str | None = None
    dcr_immutable_id: str | None = None
    stream_name: str | None = None
    tenant_id: str | None = None  # Entra tenant of the app registration
    client_id: str | None = None
    client_secret_env: str | None = None
    authority_env: str | None = None  # env var naming an authority base URL override (tests, sovereign clouds)

    @model_validator(mode="after")
    def _check(self) -> "Sink":
        if self.kind == "webhook" and not self.url:
            raise ValueError(f"sink {self.name}: webhook needs url")
        if self.kind == "sentinel":
            need = ("dce_endpoint", "dcr_immutable_id", "stream_name", "tenant_id", "client_id", "client_secret_env")
            if missing := [f for f in need if not getattr(self, f)]:
                raise ValueError(f"sink {self.name}: sentinel needs {', '.join(missing)}")
        if self.kind == "syslog":
            if not self.host:
                raise ValueError(f"sink {self.name}: syslog needs host")
            if self.port is None:
                self.port = 6514 if self.transport == "tls" else 514
        return self

    def headers(self) -> dict[str, str]:
        """HTTP headers from the named env var (JSON object). Values are secrets: never log the result."""
        raw = os.environ.get(self.headers_env, "").strip() if self.headers_env else ""
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise TypeError(f"sink {self.name}: {self.headers_env} is not a JSON object of headers")
        return {str(k): str(v) for k, v in data.items()}

    def client_secret(self) -> str:
        """The Entra app client secret from the named env var. Never log it."""
        v = os.environ.get(self.client_secret_env or "", "").strip()
        if not v:
            raise ValueError(f"sink {self.name}: {self.client_secret_env} is empty")
        return v

    def authority(self) -> str:
        over = os.environ.get(self.authority_env, "").strip() if self.authority_env else ""
        return (over or "https://login.microsoftonline.com").rstrip("/")

    def effective_ca_file(self) -> str | None:
        return self.ca_file or os.environ.get("AS_TLS_CA_FILE", "").strip() or None


class SiemSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="AS_SIEM_", extra="ignore")

    sinks: list[Sink] = []
    batch_size: int = Field(500, ge=1, le=10_000)
    interval: str = "* * * * *"  # cron
    timeout_s: float = 10.0


@lru_cache
def siem_settings() -> SiemSettings:
    return SiemSettings()
