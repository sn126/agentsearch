"""Basis: which sources support which output field.

Pure functions (no I/O) so workflow code can use them, plus `record_cited` for the run_retrieval rows.
Basis wire shape: {dotted_field_path: FieldBasis-as-dict}.
"""
import copy
import re
from typing import Any

from agentsearch.types import Citation, FieldBasis

_MARKER = re.compile(r"\[\s*(S\d+(?:\s*[,;]\s*S\d+)*)\s*\]", re.IGNORECASE)
_CONFIDENCE_LINE = re.compile(r"(?im)^[ \t>*_]*confidence[ \t*_]*:[ \t*_]*(high|medium|low)\b[ \t*_.]*$")
CONFIDENCES = ("high", "medium", "low")


def parse_markers(text: str) -> list[str]:
    """Source ids cited as [S1], [S1, S2] or [S1][S2], unique, in order of first appearance."""
    out: list[str] = []
    for m in _MARKER.finditer(text or ""):
        for sid in re.split(r"\s*[,;]\s*", m.group(1)):
            sid = sid.strip().upper()
            if sid not in out:
                out.append(sid)
    return out


def split_confidence(text: str) -> tuple[str, str | None]:
    """Strip a trailing model-stated `Confidence: x` line. -> (answer, confidence or None)."""
    matches = list(_CONFIDENCE_LINE.finditer(text or ""))
    if not matches:
        return text, None
    m = matches[-1]
    answer = (text[: m.start()] + text[m.end():]).rstrip()
    return answer, m.group(1).lower()


_SUPPORT_LINE = re.compile(r"(?im)^[ \t>*_]*support[ \t*_]*:[ \t*_]*(none|partial|full)\b[ \t*_.]*$")
# A short answer that says nothing was found. Only used together with `Confidence: low`.
_NOTHING_FOUND = re.compile(
    r"(?i)\b(could(?: not|n't)|can(?:not|'t)|did(?: not|n't)|unable to)\b[^.\n]{0,60}\b(find|locate|answer)\b"
    r"|\bno (relevant |matching |supporting )?(information|documents?|sources?|results?|mention|evidence)\b"
    r"|\b(?:do(?: not|n't)|does(?: not|n't)) (?:contain|mention|include|cover|address)\b"
    r"|\bnothing\b[^.\n]{0,40}\b(found|relevant|about|on)\b")
UNSUPPORTED_MAX_CHARS = 400


def split_support(text: str) -> tuple[str, str | None]:
    """Strip a trailing model-stated `Support: none|partial|full` line. -> (answer, support or None)."""
    matches = list(_SUPPORT_LINE.finditer(text or ""))
    if not matches:
        return text, None
    m = matches[-1]
    return (text[: m.start()] + text[m.end():]).rstrip(), m.group(1).lower()


def is_unsupported(answer: str, confidence: str | None, support: str | None) -> bool:
    """True when no source supports the answer, so it must carry no citations (UX review: an unrelated
    document was cited in a "found nothing" answer). The model says so with `Support: none`; failing that, a
    short low-confidence answer that says nothing was found counts."""
    if support is not None:
        return support == "none"
    body = _MARKER.sub("", answer or "").strip()
    return confidence == "low" and len(body) <= UNSUPPORTED_MAX_CHARS and bool(_NOTHING_FOUND.search(body))


def strip_markers(text: str) -> str:
    """Remove [S1]-style markers (and the space before them) from an unsupported answer."""
    return re.sub(r"[ \t]*" + _MARKER.pattern, "", text or "", flags=re.IGNORECASE)


def _citation(src: dict[str, Any]) -> Citation:
    return Citation(sid=src["sid"], doc_id=src["doc_id"], doc_version=src["doc_version"],
                    chunk_ids=list(src.get("chunk_ids") or []), excerpt=src.get("excerpt"))


def _usable(sources: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {s["sid"]: s for s in sources if not s.get("dropped")}


def chat_basis(answer: str, sources: list[dict[str, Any]], confidence: str | None = None) -> dict[str, Any]:
    by_sid = _usable(sources)
    cits = [_citation(by_sid[sid]) for sid in parse_markers(answer) if sid in by_sid]
    fb = FieldBasis(citations=cits, reasoning="", confidence=confidence if confidence in CONFIDENCES else "medium")
    return {"answer": fb.model_dump(mode="json")}


def normalize_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Structured outputs need additionalProperties:false on every object; add it where it is missing."""
    s = copy.deepcopy(schema)

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("type") == "object" or "properties" in node:
                node.setdefault("additionalProperties", False)
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(s)
    return s


def wrapper_schema(user_schema: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object", "additionalProperties": False, "required": ["output", "basis"],
        "properties": {
            "output": normalize_schema(user_schema),
            "basis": {"type": "array", "items": {
                "type": "object", "additionalProperties": False,
                "required": ["field", "citations", "reasoning", "confidence"],
                "properties": {
                    "field": {"type": "string"},
                    "citations": {"type": "array", "items": {"type": "string"}},
                    "reasoning": {"type": "string"},
                    "confidence": {"enum": list(CONFIDENCES)},
                }}},
        },
    }


def research_basis(entries: list[dict[str, Any]], sources: list[dict[str, Any]]) -> dict[str, Any]:
    """Wrapper-schema basis entries -> {field: FieldBasis}. Unknown or dropped sids are discarded; repeated
    fields merge their citations and keep the lowest confidence."""
    by_sid = _usable(sources)
    rank = {c: i for i, c in enumerate(CONFIDENCES)}
    out: dict[str, FieldBasis] = {}
    for e in entries or []:
        field = str(e.get("field") or "").strip()
        if not field:
            continue
        sids = []
        for c in e.get("citations") or []:
            sid = str(c).strip().strip("[]").upper()
            if sid in by_sid and sid not in sids:
                sids.append(sid)
        conf = e.get("confidence") if e.get("confidence") in CONFIDENCES else "medium"
        fb = FieldBasis(citations=[_citation(by_sid[s]) for s in sids], reasoning=str(e.get("reasoning") or ""),
                        confidence=conf)
        if field in out:
            prev = out[field]
            seen = {c.sid for c in prev.citations}
            prev.citations.extend(c for c in fb.citations if c.sid not in seen)
            if rank[fb.confidence] > rank[prev.confidence]:
                prev.confidence = fb.confidence
            if fb.reasoning:
                prev.reasoning = (prev.reasoning + " " + fb.reasoning).strip()
        else:
            out[field] = fb
    return {k: v.model_dump(mode="json") for k, v in out.items()}


def cited_rows(basis: dict[str, Any]) -> list[tuple[str, str, int]]:
    """(chunk_id, doc_id, doc_version) for every cited chunk, unique."""
    rows: dict[str, tuple[str, str, int]] = {}
    for fb in (basis or {}).values():
        for c in fb.get("citations") or []:
            for ch in c.get("chunk_ids") or []:
                rows.setdefault(ch, (ch, c["doc_id"], int(c["doc_version"])))
    return list(rows.values())


def cited_doc_ids(basis: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for fb in (basis or {}).values():
        for c in fb.get("citations") or []:
            if c["doc_id"] not in out:
                out.append(c["doc_id"])
    return out


# ---------------------------------------------------------------- dotted paths (shared with redaction)

_MISSING = object()


def _seg(container: Any, seg: str) -> tuple[Any, Any]:
    if isinstance(container, list) and seg.isdigit():
        i = int(seg)
        return (i, container[i]) if i < len(container) else (i, _MISSING)
    if isinstance(container, dict):
        return seg, container.get(seg, _MISSING)
    return seg, _MISSING


def get_path(obj: Any, path: str) -> Any:
    cur = obj
    for seg in path.split("."):
        _, cur = _seg(cur, seg)
        if cur is _MISSING:
            return None
    return cur


def set_path(obj: Any, path: str, value: Any) -> bool:
    """Set obj[path] in place; returns False if the parent of the path does not exist."""
    segs = path.split(".")
    cur = obj
    for seg in segs[:-1]:
        _, cur = _seg(cur, seg)
        if cur is _MISSING:
            return False
    last = segs[-1]
    if isinstance(cur, list) and last.isdigit() and int(last) < len(cur):
        cur[int(last)] = value
        return True
    if isinstance(cur, dict):
        cur[last] = value
        return True
    return False


def sub_schema(schema: dict[str, Any], path: str) -> dict[str, Any] | None:
    cur: Any = schema
    for seg in path.split("."):
        if not isinstance(cur, dict):
            return None
        if seg.isdigit() and isinstance(cur.get("items"), dict):
            cur = cur["items"]
        elif isinstance(cur.get("properties"), dict) and seg in cur["properties"]:
            cur = cur["properties"][seg]
        else:
            return None
    return cur if isinstance(cur, dict) else None


def merge_field(output: Any, basis: dict[str, Any], field: str, child_output: dict[str, Any],
                child_basis: dict[str, Any]) -> bool:
    """Merge an escalated child's `{"value": ...}` result into output/basis at `field` (in place)."""
    if not isinstance(child_output, dict) or "value" not in child_output:
        return False
    if not set_path(output, field, child_output["value"]):
        return False
    for k in [k for k in basis if k == field or k.startswith(field + ".")]:
        del basis[k]
    for k, fb in (child_basis or {}).items():
        if k == "value":
            basis[field] = fb
        elif k.startswith("value."):
            basis[field + k[len("value"):]] = fb
    return True
