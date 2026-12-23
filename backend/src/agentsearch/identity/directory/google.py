"""Google Workspace directory pull (Admin SDK Directory API v1).

Requests (all GET, paged with pageToken/nextPageToken):
  /admin/directory/v1/users?customer=my_customer&maxResults=500&projection=basic
  /admin/directory/v1/groups?customer=my_customer&maxResults=200
  /admin/directory/v1/groups/{groupKey}/members?maxResults=200
Scopes: admin.directory.user.readonly, admin.directory.group.readonly, admin.directory.group.member.readonly
(domain-wide delegation or an admin's OAuth consent; only the workspace owner can grant it).

Keys match what the Drive connector emits: users user:<primaryEmail> (aliases: other addresses), groups
group:<email> (aliases: group aliases). Member types: USER, GROUP, CUSTOMER (everyone in the organisation),
EXTERNAL (an address outside the directory: an external principal keyed user:<email>).
"""
from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable

import httpx

from agentsearch.identity.directory import DirGroup, DirMember, DirUser, Page, _all

BASE = "https://admin.googleapis.com/admin/directory/v1"
SCOPES = ("https://www.googleapis.com/auth/admin.directory.user.readonly",
          "https://www.googleapis.com/auth/admin.directory.group.readonly",
          "https://www.googleapis.com/auth/admin.directory.group.member.readonly")


class GoogleDirectory:
    source = "google"

    def __init__(self, client: httpx.AsyncClient, token: Callable[[], Awaitable[str]], customer: str = "my_customer",
                 base: str = BASE):
        self.client, self.token, self.customer, self.base = client, token, customer, base

    async def _get(self, path: str, params: dict, key: str, cursor: str | None) -> tuple[list[dict], str | None]:
        q = dict(params, **({"pageToken": cursor} if cursor else {}))
        r = await self.client.get(f"{self.base}{path}", params=q,
                                  headers={"Authorization": f"Bearer {await self.token()}"})
        r.raise_for_status()
        body = r.json()
        return body.get(key) or [], body.get("nextPageToken") or None

    async def page(self, what: str, cursor: str | None = None, group: DirGroup | None = None) -> Page:
        """One page of `what` (users | groups | members of `group`); resumable from `cursor` (the pageToken)."""
        if what == "users":
            raw, nxt = await self._get("/users", {"customer": self.customer, "maxResults": 500,
                                                  "projection": "basic"}, "users", cursor)
            return Page([x for x in map(_user, raw) if x], nxt)
        if what == "groups":
            raw, nxt = await self._get("/groups", {"customer": self.customer, "maxResults": 200}, "groups", cursor)
            return Page([x for x in map(_group, raw) if x], nxt)
        raw, nxt = await self._get(f"/groups/{group.id}/members", {"maxResults": 200}, "members", cursor)
        return Page([_member(m) for m in raw], nxt)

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
    primary = (u.get("primaryEmail") or "").strip().lower()
    if not primary:
        return None
    others = {(e.get("address") or "").strip().lower() for e in u.get("emails") or []}
    others |= {a.strip().lower() for a in u.get("aliases") or []}
    return DirUser(id=u["id"], key=f"user:{primary}", alias_keys=sorted(f"user:{a}" for a in others if a),
                   display_name=(u.get("name") or {}).get("fullName"),
                   active=not (u.get("suspended") or u.get("archived")))


def _group(g: dict) -> DirGroup | None:
    email = (g.get("email") or "").strip().lower()
    if not email:
        return None
    return DirGroup(id=g["id"], key=f"group:{email}",
                    alias_keys=sorted(f"group:{a.strip().lower()}" for a in g.get("aliases") or []),
                    display_name=g.get("name"))


def _member(m: dict) -> DirMember:
    t = (m.get("type") or "").upper()
    email = (m.get("email") or "").strip().lower()
    if t == "USER":
        return DirMember(id=m.get("id") or email, kind="user", key=f"user:{email}" if email else None)
    if t == "GROUP":
        return DirMember(id=m.get("id") or email, kind="group")
    if t == "CUSTOMER":
        return DirMember(id=m.get("id") or "customer", kind="everyone")
    # EXTERNAL and anything new: only its own address
    return DirMember(id=m.get("id") or email, kind="external", key=f"user:{email}" if email else None)
