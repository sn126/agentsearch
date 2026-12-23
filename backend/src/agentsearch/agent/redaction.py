"""Read-time redaction.

A stored run keeps what the agent saw. Every read re-checks the cited docs against the reader's principal *now*
(`acl.readable_docs`) and redacts fields whose support the reader can no longer see.
- strict (default): redact a field if any of its cited docs is unreadable.
- lenient: redact a field only if none of its cited docs is readable.
Unreadable citations lose their excerpt everywhere; a redacted field also loses its reasoning.
"""
import copy
from typing import Any, Literal

from psycopg import AsyncConnection

from agentsearch import acl
from agentsearch.agent.basis import cited_doc_ids, set_path
from agentsearch.types import Principal

Policy = Literal["strict", "lenient"]
REDACTED = {"redacted": True, "reason": "access_changed"}


def apply_redaction(output: Any, basis: dict[str, Any] | None, readable: set[str],
                    policy: Policy = "strict") -> tuple[Any, dict[str, Any] | None, dict[str, Any]]:
    """Pure part of `redact`: `readable` is the set of cited doc ids the reader can read now."""
    out = copy.deepcopy(output)
    b = copy.deepcopy(basis) if basis is not None else None
    redacted: list[str] = []
    unreadable_docs: set[str] = set()
    for field, fb in (b or {}).items():
        cits = fb.get("citations") or []
        docs = {c["doc_id"] for c in cits}
        bad = docs - readable
        unreadable_docs |= bad
        if not docs:
            continue
        hide = bool(bad) if policy == "strict" else bad == docs
        for c in cits:
            if c["doc_id"] in bad:
                c["excerpt"] = None
                c["redacted"] = True
        if hide:
            fb["redacted"] = True
            fb["reasoning"] = ""
            redacted.append(field)
            if out is not None:
                set_path(out, field, dict(REDACTED))
    report = {"policy": policy, "redacted_fields": redacted, "unreadable_citations": len(unreadable_docs)}
    return out, b, report


async def redact(conn: AsyncConnection, p: Principal, output: Any, basis: dict[str, Any] | None,
                 policy: Policy = "strict") -> tuple[Any, dict[str, Any] | None, dict[str, Any]]:
    readable = set(await acl.readable_docs(conn, p, cited_doc_ids(basis or {})))
    return apply_redaction(output, basis, readable, policy)
