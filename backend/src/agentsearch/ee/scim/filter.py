"""SCIM 2.0 filter expressions (RFC 7644 §3.4.2.2): parse once, evaluate against a resource dict.

Grammar: attrPath op value | attrPath pr | expr and/or expr | not (expr) | (expr) | attrPath[valFilter].
Operators eq ne co sw ew gt ge lt le pr. Attribute names are case-insensitive; string comparison is
case-insensitive except for caseExact attributes (id, externalId, value of members). A complex multi-valued
attribute compared with a plain value compares its `value` sub-attribute (Entra: `members eq "<id>"`).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

OPS = {"eq", "ne", "co", "sw", "ew", "gt", "ge", "lt", "le"}
CASE_EXACT = {"id", "externalid", "members.value", "value"}
_TOKEN = re.compile(r'\s*(?:(\()|(\))|(\[)|(\])|("(?:[^"\\]|\\.)*")|([^\s()\[\]"]+))')


class FilterError(ValueError):
    """Malformed or unsupported filter (SCIM 400 invalidFilter)."""


@dataclass
class Cmp:
    path: str  # lower-cased dotted path, URN prefix stripped
    op: str
    value: Any = None


@dataclass
class Logic:
    op: str  # and | or
    left: Any
    right: Any


@dataclass
class Not:
    expr: Any


@dataclass
class ValuePath:
    attr: str
    expr: Any
    sub: str | None = None  # attr[filter].sub (PATCH paths only)


def _tokens(s: str) -> list[str]:
    out, pos = [], 0
    while pos < len(s):
        m = _TOKEN.match(s, pos)
        if not m or m.end() == pos:
            if s[pos:].strip() == "":
                break
            raise FilterError(f"cannot parse filter near {s[pos:pos + 20]!r}")
        tok = next(g for g in m.groups() if g is not None)
        out.append(tok)
        pos = m.end()
    return out


def norm_path(p: str) -> str:
    """Strip a schema URN prefix ("urn:...:User:name.givenName" -> "name.givenname") and lower-case."""
    if p.lower().startswith("urn:"):
        core = ("urn:ietf:params:scim:schemas:core:2.0:user:", "urn:ietf:params:scim:schemas:core:2.0:group:")
        low = p.lower()
        for c in core:
            if low.startswith(c):
                return p[len(c):].lower()
        return p.lower()  # extension attribute: keep the URN (resource stores it under the URN key)
    return p.lower()


def _literal(tok: str) -> Any:
    if tok.startswith('"'):
        return re.sub(r'\\(.)', r'\1', tok[1:-1])
    low = tok.lower()
    if low in ("true", "false"):
        return low == "true"
    if low == "null":
        return None
    try:
        return float(tok) if "." in tok else int(tok)
    except ValueError:
        raise FilterError(f"bad value {tok!r}") from None


class _Parser:
    def __init__(self, s: str):
        self.t = _tokens(s)
        self.i = 0

    def peek(self) -> str | None:
        return self.t[self.i] if self.i < len(self.t) else None

    def take(self) -> str:
        if self.i >= len(self.t):
            raise FilterError("unexpected end of filter")
        self.i += 1
        return self.t[self.i - 1]

    def parse(self):
        e = self.expr_or()
        if self.peek() is not None:
            raise FilterError(f"unexpected {self.peek()!r}")
        return e

    def expr_or(self):
        e = self.expr_and()
        while (self.peek() or "").lower() == "or":
            self.take()
            e = Logic("or", e, self.expr_and())
        return e

    def expr_and(self):
        e = self.atom()
        while (self.peek() or "").lower() == "and":
            self.take()
            e = Logic("and", e, self.atom())
        return e

    def atom(self):
        tok = self.take()
        if tok == "(":
            e = self.expr_or()
            if self.take() != ")":
                raise FilterError("missing )")
            return e
        if tok.lower() == "not":
            if self.take() != "(":
                raise FilterError("not must be followed by (")
            e = self.expr_or()
            if self.take() != ")":
                raise FilterError("missing )")
            return Not(e)
        path = tok
        if self.peek() == "[":
            self.take()
            inner = self.expr_or()
            if self.take() != "]":
                raise FilterError("missing ]")
            return ValuePath(norm_path(path), inner)
        op = self.take().lower()
        if op == "pr":
            return Cmp(norm_path(path), "pr")
        if op not in OPS:
            raise FilterError(f"unsupported operator {op!r}")
        return Cmp(norm_path(path), op, _literal(self.take()))


def parse(s: str):
    if not s or not s.strip():
        raise FilterError("empty filter")
    return _Parser(s).parse()


def parse_path(s: str) -> tuple[str, Any, str | None]:
    """PATCH path -> (attr, value filter or None, sub-attribute or None). `emails[type eq "work"].value`."""
    m = re.fullmatch(r'\s*([^\[\]]+?)(?:\[(.*)\])?(?:\.([A-Za-z0-9_$-]+))?\s*', s or "")
    if not m:
        raise FilterError(f"invalid path {s!r}")
    attr, flt, sub = m.group(1), m.group(2), m.group(3)
    if flt is None and sub is None:
        return norm_path(attr), None, None
    return norm_path(attr), parse(flt) if flt is not None else None, sub.lower() if sub else None


def get_ci(obj: dict, key: str) -> Any:
    for k, v in obj.items():
        if k.lower() == key:
            return v
    return None


def _resolve(res: dict, path: str) -> list[Any]:
    """All values at a dotted path (multi-valued attributes fan out)."""
    if path.startswith("urn:"):
        urn, _, attr = path.rpartition(":")
        ext = get_ci(res, urn)
        if not isinstance(ext, dict):
            return []
        return _resolve(ext, attr)
    vals: list[Any] = [res]
    for part in path.split("."):
        nxt: list[Any] = []
        for v in vals:
            items = v if isinstance(v, list) else [v]
            for it in items:
                if isinstance(it, dict):
                    x = get_ci(it, part)
                    if x is not None:
                        nxt.extend(x if isinstance(x, list) else [x])
        vals = nxt
    return vals


def _cmp(actual: Any, op: str, want: Any, exact: bool) -> bool:
    if isinstance(actual, dict):  # complex value compared with a plain value: its `value`
        actual = get_ci(actual, "value")
    if isinstance(actual, str) and isinstance(want, str):
        a, w = (actual, want) if exact else (actual.lower(), want.lower())
        return {"eq": a == w, "ne": a != w, "co": w in a, "sw": a.startswith(w), "ew": a.endswith(w),
                "gt": a > w, "ge": a >= w, "lt": a < w, "le": a <= w}[op]
    if op == "eq":
        return actual == want
    if op == "ne":
        return actual != want
    try:
        return {"gt": actual > want, "ge": actual >= want, "lt": actual < want, "le": actual <= want}[op]
    except (TypeError, KeyError):
        return False


def matches(expr, res: dict) -> bool:
    if isinstance(expr, Logic):
        if expr.op == "and":
            return matches(expr.left, res) and matches(expr.right, res)
        return matches(expr.left, res) or matches(expr.right, res)
    if isinstance(expr, Not):
        return not matches(expr.expr, res)
    if isinstance(expr, ValuePath):
        items = get_ci(res, expr.attr) if not expr.attr.startswith("urn:") else _resolve(res, expr.attr)
        items = items if isinstance(items, list) else ([items] if items is not None else [])
        return any(isinstance(it, dict) and matches(expr.expr, it) for it in items)
    vals = _resolve(res, expr.path)
    if expr.op == "pr":
        return any(v not in (None, "", [], {}) for v in vals)
    exact = expr.path in CASE_EXACT
    if expr.op == "ne":
        return all(_cmp(v, "ne", expr.value, exact) for v in vals)
    return any(_cmp(v, expr.op, expr.value, exact) for v in vals)


def simple_eq(expr) -> tuple[str, Any] | None:
    """(path, value) when the filter is one `path eq value` (the provisioning lookups), for an indexed fast path."""
    if isinstance(expr, Cmp) and expr.op == "eq":
        return expr.path, expr.value
    return None
