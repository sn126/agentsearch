"""Connector manifests: read from each connector's `spec` op and cached
per process (a manifest only changes with a deploy)."""
import asyncio
import copy

from agentsearch.connectors.runner import KINDS, ConnectorError, run_op

_cache: dict[str, dict] = {}


async def manifest(kind: str) -> dict:
    if kind not in KINDS:
        raise ConnectorError(f"unknown connector kind {kind!r}")
    if kind not in _cache:
        recs = await run_op(kind, "spec", {})
        spec = next((r for r in recs if r.get("type") == "spec"), None)
        if spec is None or not isinstance(spec.get("manifest"), dict):
            raise ConnectorError(f"connector {kind} spec has no manifest")
        _cache[kind] = spec["manifest"]
    return copy.deepcopy(_cache[kind])


async def all_manifests() -> list[dict]:
    return list(await asyncio.gather(*(manifest(k) for k in KINDS)))


def method(m: dict, method_id: str) -> dict | None:
    return next((x for x in m.get("methods") or [] if x.get("id") == method_id), None)


def secret_fields(m: dict) -> set[str]:
    """Config keys whose values are secrets: every `secret` or `file` field of any method."""
    return {f["key"] for x in m.get("methods") or [] for f in x.get("fields") or []
            if f.get("type") in ("secret", "file")}
