"""Principals reported by source connectors: groups the source itself defines and expands (SharePoint
site groups, Active Directory groups read over LDAP), user aliases, and links of an object-id key to the directory.

Connector record `{"type": "principal", ...}`:
  {"kind": "group", "key": "group:ad:<SID>" | "group:sp:<site collection>:<id>", "display_name"?, "external_id"?,
   "members": [member keys]}            the group's complete direct membership (a snapshot: replaces the previous one)
  {"kind": "user", "key": "user:<addr>", "alias_keys": ["user:<other addr>"], "external_id"?}
                                        one person known under two addresses (UPN and mail)
  {"kind": "user", "key": "user:entra:<object id>", "link": {"source": "entra", "external_id": "<object id>"}}
                                        an ACL key that names a directory object by id: attached as an alias key to
                                        the principal the Entra directory pull created for that id (if any yet)

Every row written here has source `connector:<connector id>`, so a connector only ever replaces its own edges and
aliases, never those of SCIM or a directory pull, and its rows go when the connector is deleted (`forget`).
Guards, so a connector cannot widen access beyond its own namespace:
  - a connector defines memberships only of groups in its kind's namespace (sharepoint: group:sp:, smb: group:ad:);
  - member and user principals it introduces are created as `external` placeholders (upgraded, and re-keyed by
    adopt_user, when a directory later knows them), never as directory users;
  - alias keys are attached only when no other principal owns them (identity.set_alias), which narrows on conflict.
"""
from __future__ import annotations

import logging
from uuid import UUID

from agentsearch import identity

log = logging.getLogger("agentsearch.connector_principals")
GROUP_NAMESPACES = {"sharepoint": ("group:sp:",), "smb": ("group:ad:",)}
MAX_MEMBERS = 200_000


def source_for(connector_id: UUID | str) -> str:
    return f"connector:{connector_id}"


def _valid_key(k: object) -> bool:
    return isinstance(k, str) and 2 < len(k) <= 512 and (k.startswith(("user:", "group:"))) and "\x00" not in k


async def _ensure_external(conn, tenant_id, key: str, src: str) -> int:
    kind = "group" if key.startswith("group:") else "external"
    return await identity.ensure(conn, tenant_id, key, kind, src)


async def apply(conn, tenant_id: UUID | str, connector_id: UUID | str, kind: str, rec: dict) -> str:
    """Apply one principal record. Returns what happened (for counters): group | user | link | ignored."""
    src = source_for(connector_id)
    key = rec.get("key")
    if not _valid_key(key):
        return "ignored"
    if rec.get("kind") == "group":
        if not key.startswith(GROUP_NAMESPACES.get(kind, ())):
            log.warning("connector %s (%s) reported group %s outside its namespace: ignored", connector_id, kind, key)
            return "ignored"
        gid = await identity.ensure(conn, tenant_id, key, "group", src,
                                    display_name=rec.get("display_name") or None)
        if rec.get("external_id"):
            await identity.set_alias(conn, tenant_id, gid, src, str(rec["external_id"])[:512])
        members = [m for m in (rec.get("members") or [])[:MAX_MEMBERS] if _valid_key(m)]
        ids = [await _ensure_external(conn, tenant_id, m, src) for m in dict.fromkeys(members)]
        await identity.replace_members(conn, tenant_id, gid, ids, src)
        return "group"
    if rec.get("kind") != "user" or not key.startswith("user:"):
        return "ignored"
    link = rec.get("link")
    if isinstance(link, dict):
        if link.get("source") != "entra" or not link.get("external_id"):
            return "ignored"
        p = await identity.find_alias(conn, tenant_id, "entra", str(link["external_id"]))
        if p is None or p["kind"] == "group":
            return "ignored"  # not (yet) known to the directory: the key stays unresolved (grants nothing)
        await identity.set_alias(conn, tenant_id, p["id"], src, f"link:{link['external_id']}", key)
        return "link"
    aliases = [a for a in rec.get("alias_keys") or [] if _valid_key(a) and a.startswith("user:") and a != key]
    owner = await identity.find(conn, tenant_id, key)
    if owner is None:
        owner = next((p for p in [await identity.find(conn, tenant_id, a) for a in aliases] if p is not None), None)
    pid = owner["id"] if owner is not None else await _ensure_external(conn, tenant_id, key, src)
    if owner is not None and owner["kind"] == "group":
        return "ignored"
    for i, a in enumerate([key, *aliases]):
        if await identity.find(conn, tenant_id, a) is None:
            await identity.set_alias(conn, tenant_id, pid, src, f"{rec.get('external_id') or key}:{i}", a)
    return "user"


async def forget(conn, tenant_id: UUID | str, connector_id: UUID | str) -> dict:
    """The connector was deleted: drop its membership edges and aliases (closure and caches follow by trigger).
    Group principals it created stay as empty groups (documents of other sources may still name them)."""
    src = source_for(connector_id)
    e = await conn.execute("DELETE FROM principal_membership WHERE tenant_id = %s AND source = %s",
                           (str(tenant_id), src))
    a = await conn.execute("DELETE FROM principal_alias WHERE tenant_id = %s AND source = %s", (str(tenant_id), src))
    return {"edges": e.rowcount, "aliases": a.rowcount}
