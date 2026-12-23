"""Tiny deterministic JSON-Schema instance generator (object/array/string/number/integer/boolean/enum/...)."""
from typing import Any


def _resolve(schema: dict, root: dict) -> dict:
    seen = 0
    while isinstance(schema, dict) and "$ref" in schema and seen < 20:
        seen += 1
        ref = schema["$ref"]
        node: Any = root
        if ref.startswith("#/"):
            for part in ref[2:].split("/"):
                node = node[part.replace("~1", "/").replace("~0", "~")]
        extra = {k: v for k, v in schema.items() if k != "$ref"}
        schema = {**node, **extra}
    return schema


def _merge_all(schema: dict, root: dict) -> dict:
    if "allOf" in schema:
        merged = {k: v for k, v in schema.items() if k != "allOf"}
        for sub in schema["allOf"]:
            sub = _merge_all(_resolve(sub, root), root)
            for k, v in sub.items():
                if k == "properties":
                    merged["properties"] = {**merged.get("properties", {}), **v}
                elif k == "required":
                    merged["required"] = list(dict.fromkeys([*merged.get("required", []), *v]))
                else:
                    merged.setdefault(k, v)
        return merged
    return schema


def generate(schema: dict | bool, root: dict | None = None, name: str = "value", depth: int = 0) -> Any:
    root = root if root is not None else (schema if isinstance(schema, dict) else {})
    if schema is True or schema == {}:
        return f"{name} [S1]"
    if not isinstance(schema, dict):
        return None
    schema = _merge_all(_resolve(schema, root), root)
    if "const" in schema:
        return schema["const"]
    if "enum" in schema:
        return schema["enum"][0]
    if "default" in schema:
        return schema["default"]
    for key in ("anyOf", "oneOf"):
        if schema.get(key):
            # prefer a non-null branch
            branches = [b for b in schema[key] if _resolve(b, root).get("type") != "null"] or schema[key]
            return generate(branches[0], root, name, depth + 1)
    t = schema.get("type")
    if isinstance(t, list):
        t = next((x for x in t if x != "null"), t[0] if t else None)
    if t is None:
        t = "object" if "properties" in schema else "array" if "items" in schema else "string"
    if t == "object":
        props: dict = schema.get("properties", {})
        out = {}
        for k, sub in props.items():
            out[k] = generate(sub, root, k, depth + 1)
        for k in schema.get("required", []):
            out.setdefault(k, f"{k} [S1]")
        return out
    if t == "array":
        item = schema.get("items", True)
        n = max(int(schema.get("minItems", 0)), 1 if depth < 3 else 0)
        if "maxItems" in schema:
            n = min(n, int(schema["maxItems"]))
        return [generate(item, root, name, depth + 1) for _ in range(n)]
    if t == "string":
        fmt = schema.get("format")
        if fmt == "date":
            return "2026-01-01"
        if fmt == "date-time":
            return "2026-01-01T00:00:00Z"
        if fmt in ("uri", "url"):
            return "https://example.com/s1"
        if fmt == "email":
            return "fake@example.com"
        s = f"Fake {name} [S1]"
        mn, mx = schema.get("minLength"), schema.get("maxLength")
        if mx is not None and len(s) > int(mx):
            s = s[: int(mx)]
        if mn is not None and len(s) < int(mn):
            s = s + "x" * (int(mn) - len(s))
        return s
    if t in ("integer", "number"):
        lo, hi = schema.get("minimum"), schema.get("maximum")
        v: float = 1
        if "exclusiveMinimum" in schema and isinstance(schema["exclusiveMinimum"], (int, float)):
            lo = schema["exclusiveMinimum"] + 1
        if lo is not None and v < lo:
            v = lo
        if hi is not None and v > hi:
            v = hi
        if schema.get("multipleOf"):
            m = schema["multipleOf"]
            v = (int(v // m) + (1 if v % m else 0)) * m
        return int(v) if t == "integer" else float(v)
    if t == "boolean":
        return True
    if t == "null":
        return None
    return f"{name} [S1]"


def leaf_paths(value: Any, prefix: str = "") -> list[str]:
    """Dotted paths to scalar leaves; list elements are `key.0`. Empty containers yield their own path."""
    if isinstance(value, dict) and value:
        return [p for k, v in value.items() for p in leaf_paths(v, f"{prefix}.{k}" if prefix else k)]
    if isinstance(value, list) and value:
        return [p for i, v in enumerate(value) for p in leaf_paths(v, f"{prefix}.{i}" if prefix else str(i))]
    return [prefix or "output"]


def is_research_wrapper(schema: dict) -> bool:
    props = schema.get("properties") or {}
    if schema.get("type") != "object" or "output" not in props or "basis" not in props:
        return False
    items = props["basis"].get("items", {}) if isinstance(props["basis"], dict) else {}
    return {"field", "citations", "reasoning", "confidence"} <= set(items.get("required", []))


def generate_structured(schema: dict) -> Any:
    if is_research_wrapper(schema):
        output = generate(schema["properties"]["output"], schema, "output", 1)
        paths = leaf_paths(output)
        basis = [
            {"field": p, "citations": ["S1", "S2"], "reasoning": f"Supported by sources S1 and S2 for {p}.",
             "confidence": "high" if i == 0 else "low"}
            for i, p in enumerate(paths)
        ]
        return {"output": output, "basis": basis}
    return generate(schema)
