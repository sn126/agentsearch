"""Directory pull: enumerate users, groups and nested memberships from an IdP directory and
reconcile them into the identity graph as one source ('google', 'entra').

A `DirectorySource` yields users, groups and each group's direct members; `sync_directory` makes the graph
match: principals upserted with per-source aliases, the source's membership edges replaced, members the
directory does not list as users recorded as 'external' principals (guests; they still match their own
`user:<email>`), and groups/users that disappeared from the directory lose this source's edges (users owned
by the source are deactivated). Edges asserted by other sources (SCIM, local) are never touched.

Implemented against fakes only: live calls need OAuth consent for directory scopes (Google Admin SDK
admin.directory.{user,group,group.member}.readonly; Microsoft Graph User.Read.All + GroupMember.Read.All
application permissions), which only the workspace owner can grant.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Protocol
from uuid import UUID

from agentsearch import db, identity

log = logging.getLogger("agentsearch.directory")


@dataclass
class DirUser:
    id: str
    key: str  # canonical ACL key, user:<email>
    alias_keys: list[str] = field(default_factory=list)  # other addresses the user answers to
    display_name: str | None = None
    active: bool = True


@dataclass
class DirGroup:
    id: str
    key: str  # group:<email> (Google) or group:entra:<object id>
    alias_keys: list[str] = field(default_factory=list)
    display_name: str | None = None


@dataclass
class DirMember:
    id: str
    kind: str  # user | group | external | everyone | other
    key: str | None = None  # for external members: user:<email>


@dataclass
class Page:
    items: list
    next: str | None = None  # opaque cursor of the next page; None on the last


async def _all(src, what: str, group: DirGroup | None = None):
    cursor = None
    while True:
        p = await src.page(what, cursor, group)
        for it in p.items:
            yield it
        cursor = p.next
        if not cursor:
            return


class DirectorySource(Protocol):
    source: str

    async def page(self, what: str, cursor: str | None = None, group: DirGroup | None = None) -> Page:
        """One page of `what` ('users' | 'groups' | 'members' of `group`), resumable from `cursor`."""
        ...



async def _aliases(conn, tenant_id, pid: int, source: str, ext_id: str, keys: list[str]) -> None:
    await identity.set_alias(conn, tenant_id, pid, source, ext_id)
    await conn.execute("DELETE FROM principal_alias WHERE tenant_id = %s AND principal_id = %s AND source = %s",
                       (str(tenant_id), pid, f"{source}:alias"))
    for i, k in enumerate(sorted(set(keys))):
        await identity.set_alias(conn, tenant_id, pid, f"{source}:alias", f"{ext_id}:{i}", k)


class _DryRun(Exception):
    pass


async def sync_directory(tenant_id: UUID | str, src: DirectorySource, *, dry_run: bool = False) -> dict:
    """Pull everything from `src`, then reconcile it into the tenant's graph in one transaction."""
    users = [u async for u in _all(src, "users")]
    groups = [g async for g in _all(src, "groups")]
    members = {g.id: [m async for m in _all(src, "members", g)] for g in groups}
    return await apply_directory(tenant_id, src.source, users, groups, members, dry_run=dry_run)


async def apply_directory(tenant_id: UUID | str, source: str, users: list[DirUser], groups: list[DirGroup],
                          members: dict[str, list[DirMember]], *, dry_run: bool = False) -> dict:
    """Full reconcile of one directory source into the tenant's graph, in one transaction (all or nothing, so
    safe to run again after a crash). identity_epoch is bumped once at the end if anything changed. With
    `dry_run` the transaction is rolled back and the stats say what would have changed."""
    try:
        async with db.tenant_conn(tenant_id) as conn:
            await conn.execute("SELECT set_config('agentsearch.defer_epoch', 'on', true), "
                               "set_config('agentsearch.epoch_pending', 'off', true)")
            stats = await _apply(conn, tenant_id, source, users, groups, members)
            await conn.execute("SELECT set_config('agentsearch.defer_epoch', 'off', true)")
            pending = (await (await conn.execute(
                "SELECT current_setting('agentsearch.epoch_pending', true) AS p")).fetchone())["p"] == "on"
            if pending:
                await conn.execute("SELECT identity_bump(%s)", (str(tenant_id),))
            stats["epoch_bumps"] = int(pending)
            stats["unresolved"] = len(await identity.unresolved_keys(conn, tenant_id))
            if dry_run:
                raise _DryRun
    except _DryRun:
        pass
    log.info("directory sync tenant=%s source=%s dry_run=%s %s", tenant_id, source, dry_run, stats)
    return stats


async def _apply(conn, tenant_id: UUID | str, s: str, users: list[DirUser], groups: list[DirGroup],
                 members: dict[str, list[DirMember]]) -> dict:
    stats = {"users": len(users), "groups": len(groups), "edges_added": 0, "edges_removed": 0, "external": 0,
             "skipped_members": 0, "deactivated": 0, "groups_removed": 0}
    uid: dict[str, int] = {}
    for u in users:
        pid = await identity.adopt_user(conn, tenant_id, u.key, u.alias_keys, s, display_name=u.display_name)
        await _aliases(conn, tenant_id, pid, s, u.id, [k for k in u.alias_keys if k != u.key])
        uid[u.id] = pid
        row = await (await conn.execute("SELECT state FROM principal WHERE id = %s", (pid,))).fetchone()
        if not u.active and row["state"] == "active":
            await identity.deactivate_user(conn, tenant_id, pid)
            stats["deactivated"] += 1
        elif u.active and row["state"] != "active" and await identity.find_alias_of(conn, pid, "scim") is None:
            await conn.execute("UPDATE principal SET state = 'active' WHERE id = %s", (pid,))
    gid: dict[str, int] = {}
    for g in groups:
        pid = await identity.ensure(conn, tenant_id, g.key, "group", s, display_name=g.display_name)
        await _aliases(conn, tenant_id, pid, s, g.id, [k for k in g.alias_keys if k != g.key])
        gid[g.id] = pid
    everyone: int | None = None
    external_ids: set[str] = set()
    for g in groups:
        want: set[int] = set()
        for m in members[g.id]:
            if m.kind == "user" and m.id in uid:
                want.add(uid[m.id])
            elif m.kind == "group" and m.id in gid:
                want.add(gid[m.id])
            elif m.kind == "everyone":  # Google CUSTOMER member: every user of the directory
                if everyone is None:
                    everyone = await identity.ensure(conn, tenant_id, f"group:{s}:everyone", "group", s,
                                                     display_name="Everyone in the directory")
                    await identity.replace_members(conn, tenant_id, everyone, uid.values(), s)
                want.add(everyone)
            elif m.key:  # a member the directory does not list as its own user: a guest/external
                pid = await identity.ensure(conn, tenant_id, m.key, "external", s)
                await identity.set_alias(conn, tenant_id, pid, s, m.id)
                want.add(pid)
                stats["external"] += 1
                external_ids.add(m.id)
            else:
                stats["skipped_members"] += 1  # devices, service principals, contacts without mail
        a, r = await identity.replace_members(conn, tenant_id, gid[g.id], want, s)
        stats["edges_added"] += a
        stats["edges_removed"] += r
    # Gone from the directory: drop this source's edges; deactivate users this source owns.
    stale = await (await conn.execute(
        """SELECT p.id, p.kind, p.source, a.external_id FROM principal_alias a JOIN principal p ON p.id = a.principal_id
            WHERE a.tenant_id = %s AND a.source = %s""", (str(tenant_id), s))).fetchall()
    seen = set(uid) | set(gid) | external_ids
    for r in stale:
        if r["external_id"] in seen:
            continue
        if r["kind"] == "group":
            cur = await conn.execute(
                "DELETE FROM principal_membership WHERE tenant_id = %s AND source = %s "
                "AND (group_id = %s OR member_id = %s)", (str(tenant_id), s, r["id"], r["id"]))
            stats["edges_removed"] += cur.rowcount
            stats["groups_removed"] += 1
        else:
            await conn.execute("DELETE FROM principal_membership WHERE tenant_id = %s AND source = %s "
                               "AND member_id = %s", (str(tenant_id), s, r["id"]))
            if r["kind"] == "user" and r["source"] == s:  # a directory-owned account was deleted
                await identity.deactivate_user(conn, tenant_id, r["id"])
                stats["deactivated"] += 1
        await conn.execute("DELETE FROM principal_alias WHERE tenant_id = %s AND principal_id = %s "
                           "AND source IN (%s, %s)", (str(tenant_id), r["id"], s, f"{s}:alias"))
    return stats
