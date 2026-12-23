"""Microsoft Entra ID directory pull (Microsoft Graph v1.0).

Requests (all GET, paged with @odata.nextLink):
  /users?$select=id,userPrincipalName,mail,otherMails,displayName,accountEnabled,userType&$top=999
  /groups?$select=id,displayName,mail,proxyAddresses,securityEnabled&$top=999
  /groups/{id}/members?$select=id,userPrincipalName,mail&$top=999      (direct members; nesting via groups)
Permissions (application): User.Read.All, GroupMember.Read.All, with admin consent from the tenant owner.

Keys: users user:<userPrincipalName> with alias keys for mail and otherMails (guests' UPNs are #EXT# forms, so
their mail is what matches sign-in and sharing); groups group:entra:<object id> (what SCIM from Entra and
SharePoint ACLs use) with alias group:<mail> for mail-enabled groups. Members of type servicePrincipal, device
or orgContact are skipped (contacts cannot sign in).
"""
from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable

import httpx

from agentsearch.identity.directory import DirGroup, DirMember, DirUser, Page, _all

BASE = "https://graph.microsoft.com/v1.0"
PERMISSIONS = ("User.Read.All", "GroupMember.Read.All")


class EntraDirectory:
    source = "entra"

    def __init__(self, client: httpx.AsyncClient, token: Callable[[], Awaitable[str]], base: str = BASE):
        self.client, self.token, self.base = client, token, base

    async def _get(self, url: str) -> tuple[list[dict], str | None]:
        r = await self.client.get(url, headers={"Authorization": f"Bearer {await self.token()}",
                                                "ConsistencyLevel": "eventual"})
        r.raise_for_status()
        body = r.json()
        return body.get("value") or [], body.get("@odata.nextLink") or None

    async def page(self, what: str, cursor: str | None = None, group: DirGroup | None = None) -> Page:
        """One page of `what` (users | groups | members of `group`); resumable from `cursor` (the @odata.nextLink)."""
        if what == "users":
            raw, nxt = await self._get(cursor or (
                f"{self.base}/users?$select=id,userPrincipalName,mail,otherMails,displayName,accountEnabled,"
                "userType&$top=999"))
            return Page([x for x in map(_user, raw) if x], nxt)
        if what == "groups":
            raw, nxt = await self._get(cursor or (
                f"{self.base}/groups?$select=id,displayName,mail,proxyAddresses,securityEnabled&$top=999"))
            return Page(list(map(_group, raw)), nxt)
        raw, nxt = await self._get(cursor or (
            f"{self.base}/groups/{group.id}/members?$select=id,userPrincipalName,mail&$top=999"))
        return Page(list(map(_member, raw)), nxt)

    async def users(self) -> AsyncIterator[DirUser]:
        async for u in _all(self, "users"):
            yield u

    async def groups(self) -> AsyncIterator[DirGroup]:
        async for x in _all(self, "groups"):
            yield x

    async def members(self, group: DirGroup) -> AsyncIterator[DirMember]:
        async for m in _all(self, "members", group):
            yield m


def _user(u: dict) -> DirUser | None:
    upn = (u.get("userPrincipalName") or "").strip().lower()
    if not upn:
        return None
    addrs = {(u.get("mail") or "").strip().lower(), *((x or "").strip().lower() for x in u.get("otherMails") or [])}
    return DirUser(id=u["id"], key=f"user:{upn}", alias_keys=sorted(f"user:{a}" for a in addrs if a),
                   display_name=u.get("displayName"), active=u.get("accountEnabled", True) is not False)


def _group(g: dict) -> DirGroup:
    mail = (g.get("mail") or "").strip().lower()
    return DirGroup(id=g["id"], key=f"group:entra:{g['id']}", alias_keys=[f"group:{mail}"] if mail else [],
                    display_name=g.get("displayName"))


def _member(m: dict) -> DirMember:
    t = (m.get("@odata.type") or "").rsplit(".", 1)[-1]
    if t == "user":
        mail = (m.get("mail") or m.get("userPrincipalName") or "").strip().lower()
        return DirMember(id=m["id"], kind="user", key=f"user:{mail}" if mail else None)
    if t == "group":
        return DirMember(id=m["id"], kind="group")
    return DirMember(id=m["id"], kind="other")
