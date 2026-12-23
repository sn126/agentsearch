"""Per-run timing breakdown from the run's events (admin/debug view of GET /v1/runs/{id}?debug=1).

Inputs, all stored with the run's events:
- every event's emit time (`RunEvent.ts`, runlog.append stamps it);
- `tool_result` events: `duration_ms` (whole tool call) and, for search, `timing` (pipeline stages in ms:
  recall, acl_check, rerank, excerpts, total);
- `progress` events of source verification: `duration_ms`;
- the terminal event (`final`/`error`): `timing.llm_calls` (one entry per LLM call, from agent/loop.py) and
  `timing.finalize_ms`.

Phases are disjoint parts of total_ms (run created -> terminal event), except retrieval_ms and rerank_ms, which
break search_ms down:
- queue_ms: run created -> first event (the API's `queued` event);
- plan_ms: the first LLM call when it asked for tools (the model planning its searches);
- llm_ms: every other LLM call (tool-loop turns, final answer, structured output);
- search_ms: `search` tool calls; retrieval_ms = recall + ACL check, rerank_ms = chunk rerank + excerpt
  (sentence) rerank;
- read_ms: `extract`, `list_documents` and `query_documents` tool calls;
- verify_ms: source verification (research, core tier and above);
- finalize_ms: the finalize activity;
- other_ms: the rest (task pickup by a worker, run start / budget reservation, checkpoints, retries).
Runs recorded before emit timestamps existed have no total and no other_ms.
"""
from datetime import datetime
from typing import Any

from agentsearch.types import RunEvent

READ_TOOLS = ("extract", "list_documents", "query_documents")
_TOKEN_KEYS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
_LLM_KEYS = ("step", "channel", "stage", "ms", "ttft_ms", "model", "stop_reason", "attempts", *_TOKEN_KEYS)


def _num(v: Any) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _r(v: float | None) -> float | None:
    return None if v is None else round(v, 1)


def _ms_between(a: datetime | None, b: datetime | None) -> float | None:
    if a is None or b is None:
        return None
    return (b - a).total_seconds() * 1000


def breakdown(events: list[RunEvent], created_at: datetime | None = None) -> dict[str, Any]:
    """-> {total_ms, phases: {...}, llm_calls: [...], tools: [...], tokens: {...}, has_emit_ts}"""
    evs = sorted(events, key=lambda e: e.seq)
    stamped = [e.ts for e in evs if e.ts is not None]
    terminal = next((e for e in reversed(evs) if e.type in ("final", "error")), None)
    t_first = stamped[0] if stamped else None
    t_end = (terminal.ts if terminal is not None and terminal.ts is not None else (stamped[-1] if stamped else None))
    total = _ms_between(created_at or t_first, t_end)
    queue = _ms_between(created_at, t_first)

    tinfo = (terminal.data.get("timing") if terminal is not None else None) or {}
    calls = [c for c in tinfo.get("llm_calls") or [] if isinstance(c, dict)]
    plan = llm = 0.0
    for i, c in enumerate(calls):
        if i == 0 and c.get("stop_reason") == "tool_use":
            plan += _num(c.get("ms"))
        else:
            llm += _num(c.get("ms"))

    tools: list[dict[str, Any]] = []
    search = retrieval = rerank = read = verify = instant = 0.0
    path = None
    for e in evs:
        d = e.data or {}
        if e.type == "state" and d.get("state") == "routing":
            path = d.get("path")
        if e.type == "tool_result" and d.get("instant"):
            # the chat fast path's instant search ran in the API before the run row existed: not part of total_ms
            instant = _num(d.get("duration_ms"))
            tools.append({"name": "search", "ms": _r(instant), "step": 0, "instant": True,
                          "results": len(d.get("sids") or []), **({"stages": d["timing"]} if d.get("timing") else {})})
            continue
        if e.type == "tool_result":
            ms = _num(d.get("duration_ms"))
            entry: dict[str, Any] = {"name": d.get("name"), "ms": _r(ms), "step": d.get("step")}
            if d.get("error"):
                entry["error"] = d["error"]
            if isinstance(d.get("sids"), list):
                entry["results"] = len(d["sids"])
            st = d.get("timing") if isinstance(d.get("timing"), dict) else None
            if st:
                entry["stages"] = st
            tools.append(entry)
            if d.get("name") == "search":
                search += ms
                if st:
                    retrieval += _num(st.get("recall")) + _num(st.get("acl_check"))
                    rerank += _num(st.get("rerank")) + _num(st.get("excerpts"))
            elif d.get("name") in READ_TOOLS:
                read += ms
        elif e.type == "progress" and "verification" in d:
            verify += _num(d.get("duration_ms"))
    finalize = _num(tinfo.get("finalize_ms"))

    phases: dict[str, float | None] = {
        "queue_ms": _r(queue), "plan_ms": _r(plan), "llm_ms": _r(llm), "search_ms": _r(search),
        "retrieval_ms": _r(retrieval), "rerank_ms": _r(rerank), "read_ms": _r(read), "verify_ms": _r(verify),
        "finalize_ms": _r(finalize), "other_ms": None,
    }
    if total is not None:
        accounted = (queue or 0.0) + plan + llm + search + read + verify + finalize
        phases["other_ms"] = _r(max(0.0, total - accounted))

    tokens = {k: int(sum(_num(c.get(k)) for c in calls)) for k in _TOKEN_KEYS}
    t0 = created_at or t_first
    first_source = next((e.ts for e in evs if e.type == "source" and e.ts is not None), None)
    first_token = next((e.ts for e in evs if e.type == "delta" and e.ts is not None and (e.data or {}).get("text")
                        and (e.data or {}).get("channel", "answer") == "answer"), None)
    return {
        "total_ms": _r(total), "path": path,
        # time to first source / first answer token, from the run's creation (server side; the client adds its
        # network round trips, and for the fast path the instant search, instant_search_ms, ran just before)
        "ttfs_ms": _r(_ms_between(t0, first_source)), "ttft_ms": _r(_ms_between(t0, first_token)),
        "instant_search_ms": _r(instant) if instant else None, "phases": phases,
        "llm_calls": [{k: c.get(k) for k in _LLM_KEYS if c.get(k) is not None} for c in calls],
        "tools": tools, "tokens": tokens, "has_emit_ts": bool(stamped) and len(stamped) == len(evs),
    }
