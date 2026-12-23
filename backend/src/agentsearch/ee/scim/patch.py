"""SCIM 2.0 PATCH (RFC 7644 §3.5.2) on a resource dict, with the deviations real IdPs send:

- Entra ID: capitalised ops ("Replace", "Add"); boolean values as strings ("False"); a pathless op whose value
  object has dotted or URN-qualified keys ({"name.givenName": "x"}); `emails[type eq "work"].value` replaced when
  no element matches yet (the element is created); the enterprise `manager` set as a bare id string.
- Okta: pathless replace with {"active": false}; replace of a whole multi-valued attribute.
Group `members` operations are not applied here: the router turns them into membership edges.
"""
from __future__ import annotations

import copy
from typing import Any

from agentsearch.ee.scim import filter as F

ENTERPRISE = "urn:ietf:params:scim:schemas:extension:enterprise:2.0:user"


class PatchError(ValueError):
    def __init__(self, detail: str, scim_type: str = "invalidValue"):
        super().__init__(detail)
        self.scim_type = scim_type


def coerce(v: Any) -> Any:
    if isinstance(v, str) and v.lower() in ("true", "false"):
        return v.lower() == "true"
    return v


CANON = {k.lower(): k for k in (
    "userName", "displayName", "nickName", "profileUrl", "title", "userType", "preferredLanguage", "locale",
    "timezone", "active", "externalId", "name", "givenName", "familyName", "middleName", "formatted",
    "honorificPrefix", "honorificSuffix", "emails", "phoneNumbers", "addresses", "roles", "members", "value",
    "type", "primary", "display", "employeeNumber", "costCenter", "organization", "division", "department",
    "manager", "streetAddress", "locality", "region", "postalCode", "country",
    "urn:ietf:params:scim:schemas:extension:enterprise:2.0:User")}


def _key(obj: dict, name: str) -> str:
    """The existing key in obj matching `name` case-insensitively, else its canonical SCIM spelling."""
    for k in obj:
        if k.lower() == name.lower():
            return k
    return CANON.get(name.lower(), name)


def _container(res: dict, attr: str, create: bool) -> tuple[dict | None, str]:
    """(dict that holds the attribute, attribute name) for a normalised path (URN-qualified extension attrs live
    under their schema URN key)."""
    if attr.startswith("urn:"):
        urn, _, name = attr.rpartition(":")
        if urn.lower() == "urn:ietf:params:scim:schemas:extension:enterprise:2.0" and name.lower() == "user":
            return res, _key(res, attr)  # the whole extension object
        k = _key(res, urn)
        if k not in res:
            if not create:
                return None, name
            res[k] = {}
        return res[k], _key(res[k], name)
    return res, _key(res, attr)


def _set(res: dict, attr: str, sub: str | None, value: Any, op: str) -> None:
    holder, name = _container(res, attr, create=True)
    value = coerce(value)
    if holder is None:
        return
    if attr.startswith(ENTERPRISE) and name.lower() == "manager" and isinstance(value, str):
        value = {"value": value}
    if sub is not None:
        cur = holder.get(name)
        if not isinstance(cur, dict):
            cur = {}
            holder[name] = cur
        cur[_key(cur, sub)] = value
        return
    if op == "add" and isinstance(holder.get(name), list):
        items = value if isinstance(value, list) else [value]
        holder[name] = holder[name] + [i for i in items if i not in holder[name]]
    elif op == "add" and isinstance(holder.get(name), dict) and isinstance(value, dict):
        holder[name].update(value)
    else:
        holder[name] = value


def _apply_filtered(res: dict, op: str, attr: str, flt, sub: str | None, value: Any) -> None:
    holder, name = _container(res, attr, create=op != "remove")
    if holder is None:
        return
    items = holder.get(name)
    items = items if isinstance(items, list) else []
    hit = [i for i, it in enumerate(items) if isinstance(it, dict) and F.matches(flt, it)]
    if op == "remove":
        if sub is None:
            holder[name] = [it for i, it in enumerate(items) if i not in hit]
        else:
            for i in hit:
                items[i].pop(_key(items[i], sub), None)
        return
    if not hit:  # Entra: replace/add of emails[type eq "work"].value when there is none yet -> create it
        new: dict[str, Any] = {}
        e = flt
        if isinstance(e, F.Cmp) and e.op == "eq":
            new[e.path] = e.value
        if sub is not None:
            new[sub] = coerce(value)
        elif isinstance(value, dict):
            new.update(value)
        holder[name] = items + [new]
        return
    for i in hit:
        if sub is not None:
            items[i][_key(items[i], sub)] = coerce(value)
        elif isinstance(value, dict):
            items[i].update(value)
    holder[name] = items


def apply(resource: dict, operations: list[dict], skip_attrs: frozenset[str] = frozenset()) -> dict:
    """Return a patched copy. Attributes in `skip_attrs` (lower-case, e.g. 'members') are left to the caller."""
    res = copy.deepcopy(resource)
    if not isinstance(operations, list) or not operations:
        raise PatchError("Operations must be a non-empty list", "invalidSyntax")
    for o in operations:
        if not isinstance(o, dict):
            raise PatchError("each operation must be an object", "invalidSyntax")
        op = str(o.get("op", "")).lower()
        if op not in ("add", "remove", "replace"):
            raise PatchError(f"unsupported op {o.get('op')!r}", "invalidSyntax")
        path, value = o.get("path"), o.get("value")
        if not path:
            if op == "remove":
                raise PatchError("remove requires a path", "noTarget")
            if not isinstance(value, dict):
                raise PatchError("a pathless operation needs an object value", "invalidValue")
            for k, v in value.items():
                attr, flt, sub = F.parse_path(k)
                if attr in skip_attrs:
                    continue
                if flt is not None:
                    _apply_filtered(res, op, attr, flt, sub, v)
                else:
                    _set(res, attr, sub, v, op)
            continue
        try:
            attr, flt, sub = F.parse_path(path)
        except F.FilterError as e:
            raise PatchError(str(e), "invalidPath") from None
        if attr in skip_attrs:
            continue
        if flt is not None:
            _apply_filtered(res, op, attr, flt, sub, value)
        elif op == "remove":
            holder, name = _container(res, attr, create=False)
            if holder is not None:
                if sub is None:
                    holder.pop(name, None)
                elif isinstance(holder.get(name), dict):
                    holder[name].pop(_key(holder[name], sub), None)
        else:
            _set(res, attr, sub, value, op)
    return res
