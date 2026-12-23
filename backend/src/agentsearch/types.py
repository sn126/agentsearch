"""Shared models. Change only through a spec revision."""
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field

Mode = Literal["fast", "balanced", "deep"]
Tier = Literal["lite", "base", "core", "pro"]
Confidence = Literal["high", "medium", "low"]


class Principal(BaseModel, frozen=True):
    tenant_id: UUID
    user_id: UUID
    email: str
    principals: frozenset[str]
    role: str = "member"
    kind: str = "human"  # 'human' | 'service'
    scopes: frozenset[str] = frozenset({"*"})  # of the key used for this request
    key_id: UUID | None = None
    key_kind: str = "key"  # 'key' (API key) | 'session' (SSO session token)
    key_expires_at: datetime | None = None  # sessions only


class SearchRequest(BaseModel):
    objective: str
    queries: list[str] = Field(default_factory=list, max_length=5)
    mode: Mode = "balanced"
    max_results: int = Field(default=8, ge=1, le=50)
    connector_ids: list[str] | None = None


class SearchResult(BaseModel):
    doc_id: str
    doc_version: int
    chunk_ids: list[str]
    title: str
    uri: str | None = None  # a web URL only; never a server path
    excerpt: str
    score: float
    source_updated_at: datetime | None = None
    # Human source name, added by POST /v1/search: connector name and kind, "Kind · title" label, web link.
    source_name: str | None = None
    source_kind: str | None = None
    label: str | None = None
    external_url: str | None = None


class SearchResponse(BaseModel):
    results: list[SearchResult]
    mode: Mode
    timings_ms: dict[str, float] = Field(default_factory=dict)
    stats: dict[str, int] = Field(default_factory=dict)
    index_generation: str = "as_chunks_v1"


class ExtractRequest(BaseModel):
    doc_ids: list[str] = Field(min_length=1, max_length=20)
    objective: str | None = None
    full: bool = False


class ExtractResult(BaseModel):
    doc_id: str
    status: Literal["ok", "not_found"]
    doc_version: int | None = None
    title: str | None = None
    uri: str | None = None
    content: str | None = None


class Source(BaseModel):
    sid: str  # "S1"
    doc_id: str
    doc_version: int
    chunk_ids: list[str]
    title: str
    uri: str | None = None
    excerpt: str


class Citation(BaseModel):
    sid: str
    doc_id: str
    doc_version: int
    chunk_ids: list[str] = Field(default_factory=list)
    excerpt: str | None = None


class FieldBasis(BaseModel):
    citations: list[Citation]
    reasoning: str = ""
    confidence: Confidence = "medium"


Basis = dict[str, FieldBasis]  # dotted field path -> basis


class RunEvent(BaseModel):
    seq: int
    type: Literal["state", "delta", "tool_call", "tool_result", "source", "progress", "final", "error"]
    data: dict[str, Any]
    ts: datetime | None = None
