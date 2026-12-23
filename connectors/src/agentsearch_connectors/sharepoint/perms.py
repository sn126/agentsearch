"""SharePoint / OneDrive permissions (Graph `driveItem/permissions`) -> ACL keys, never wider than SharePoint.

Graph returns an item's effective permissions, inherited ones included (`inheritedFrom` set) and none of the
parent's when inheritance is broken, so each item is mapped from its own list. SharePoint has no deny entries.

| Graph permission                                         | key(s)                                               |
|----------------------------------------------------------|------------------------------------------------------|
| grantedToV2.user (Entra user), siteUser i:0#.f|membership|<upn> | user:<email> (+ user:<upn> when it differs); no address: user:entra:<object id>, linked to the directory principal through a `principal` record |
| grantedToV2.group, siteUser c:0t.c|tenant|<oid>, c:0o.c|federateddirectoryclaimprovider|<oid> | group:entra:<object id> (the Entra directory pull's key; nested membership comes from the directory) |
| ... |<oid>_o (owners of a Microsoft 365 group)            | group:entra:<oid>:owners (no directory principal: grants nothing, reported as unresolved) |
| grantedToV2.siteGroup (SharePoint group)                 | group:sp:<site collection id>:<group id>, members from SharePoint REST as `principal` records |
| Everyone except external users / Everyone claims         | domain:<d> for each organisation domain (the tenant-wide principal: verified-domain human members of the workspace; guests never) |
| link scope organization                                  | the same tenant-wide principal                       |
| link scope users (specific people)                       | the people in grantedToIdentitiesV2                  |
| link scope existingAccess                                | nothing (grants no one new)                          |
| link scope anonymous ("anyone with the link")            | nothing, flagged `anonymous_link`; optional config anonymous_links=organization maps it to the tenant-wide principal, never to `public` |
| expired links, applications, devices, unknown claims     | nothing                                              |
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from urllib.parse import unquote

EVERYONE_CLAIMS = ("c:0(.s|true", "c:0-.f|rolemanager|spo-grid-all-users")


@dataclass
class Ctx:
    org_domains: list[str] = field(default_factory=list)
    anonymous_links: str = "exclude"  # exclude | organization
    site_collection: str = ""  # site collection id, for SharePoint group keys
    site_groups: dict[str, "SiteGroup"] = field(default_factory=dict)  # group id -> expanded group (when known)


@dataclass
class SiteGroup:
    id: str
    title: str = ""
    members: list[str] = field(default_factory=list)  # member keys (user:/group:entra:), one per member
    everyone: bool = False  # contains an Everyone claim: the group grants the tenant-wide principal
    aliases: dict[str, list[str]] = field(default_factory=dict)  # member user key -> its other addresses


@dataclass
class Mapped:
    allow: set[str] = field(default_factory=set)
    flags: set[str] = field(default_factory=set)
    site_groups: set[str] = field(default_factory=set)
    links: dict[str, str] = field(default_factory=dict)  # user:entra:<oid> -> oid (needs a directory link)

    def digest(self) -> str:
        return hashlib.sha256("\n".join(sorted(self.allow)).encode()).hexdigest()[:16]


def sp_group_key(site_collection: str, group_id: str) -> str:
    return f"group:sp:{site_collection}:{group_id}"


def _addr(v) -> str | None:
    v = (v or "").strip().lower()
    return v if "@" in v and " " not in v else None


def claim_keys(login: str, email: str | None, ctx: Ctx, m: "Mapped | SiteGroup") -> list[str]:
    """Keys of a SharePoint claim login name (site users and site-group members)."""
    login = unquote(login or "")
    low = login.lower()
    if low.startswith(EVERYONE_CLAIMS):
        if isinstance(m, SiteGroup):
            m.everyone = True
            return []
        m.flags.add("everyone")
        return [f"domain:{d}" for d in ctx.org_domains]
    if "|federateddirectoryclaimprovider|" in low or low.startswith("c:0t.c|tenant|"):
        oid = low.rsplit("|", 1)[-1]
        if oid.endswith("_o"):
            return [f"group:entra:{oid[:-2]}:owners"]
        return [f"group:entra:{oid}"] if oid else []
    if low.startswith("i:0#.f|membership|") or low.startswith("i:0#.w|"):
        keys = []
        for a in (email, low.rsplit("|", 1)[-1]):
            a = _addr(a)
            if a and "#ext#" not in a and f"user:{a}" not in keys:
                keys.append(f"user:{a}")
        if not keys and _addr(email):
            keys.append(f"user:{_addr(email)}")
        return keys
    return []  # SHAREPOINT\system, app principals, unknown claim types: nothing


def _user_keys(u: dict, site_user: dict | None, m: Mapped) -> list[str]:
    keys = []
    for a in (u.get("email"), (site_user or {}).get("email")):
        a = _addr(a)
        if a and f"user:{a}" not in keys:
            keys.append(f"user:{a}")
    login = unquote((site_user or {}).get("loginName") or "").lower()
    if login.startswith("i:0#.f|membership|"):
        upn = _addr(login.rsplit("|", 1)[-1])
        if upn and "#ext#" not in upn and f"user:{upn}" not in keys:
            keys.append(f"user:{upn}")
    if not keys and u.get("id"):
        oid = str(u["id"]).lower()
        keys.append(f"user:entra:{oid}")
        m.links[f"user:entra:{oid}"] = oid
    return keys


def _identity(ident: dict, ctx: Ctx, m: Mapped) -> None:
    if not isinstance(ident, dict):
        return
    if ident.get("siteGroup"):
        g = ident["siteGroup"]
        gid = str(g.get("id") or "")
        if not gid:
            return
        m.allow.add(sp_group_key(ctx.site_collection, gid))
        m.site_groups.add(gid)
        sg = ctx.site_groups.get(gid)
        if sg is not None and sg.everyone:
            m.allow.update(f"domain:{d}" for d in ctx.org_domains)
            m.flags.add("everyone")
        return
    if ident.get("group"):
        g = ident["group"]
        if g.get("id"):
            m.allow.add(f"group:entra:{str(g['id']).lower()}")
        elif _addr(g.get("email")):
            m.allow.add(f"group:{_addr(g.get('email'))}")
        return
    if ident.get("user"):
        m.allow.update(_user_keys(ident["user"], ident.get("siteUser"), m))
        return
    if ident.get("siteUser"):
        su = ident["siteUser"]
        m.allow.update(claim_keys(su.get("loginName") or "", su.get("email"), ctx, m))
    # application / device identities: nothing


def _expired(p: dict, now: datetime) -> bool:
    exp = p.get("expirationDateTime") or (p.get("link") or {}).get("expirationDateTime")
    if not exp:
        return False
    try:
        return datetime.fromisoformat(str(exp).replace("Z", "+00:00")) <= now
    except ValueError:
        return False


def map_permissions(perms: list[dict], ctx: Ctx, now: datetime | None = None) -> Mapped:
    now = now or datetime.now(UTC)
    m = Mapped()
    for p in perms or []:
        if not p.get("roles") or _expired(p, now):
            continue
        link = p.get("link")
        if link:
            scope = (link.get("scope") or "").lower()
            if scope == "anonymous":
                m.flags.add("anonymous_link")
                if ctx.anonymous_links == "organization":
                    m.allow.update(f"domain:{d}" for d in ctx.org_domains)
                continue
            if scope == "organization":
                m.flags.add("organization_link")
                m.allow.update(f"domain:{d}" for d in ctx.org_domains)
                continue
            if scope == "users":
                for ident in (p.get("grantedToIdentitiesV2") or p.get("grantedToIdentities") or []):
                    _identity(ident, ctx, m)
                continue
            continue  # existingAccess and unknown scopes grant nobody new
        granted = p.get("grantedToV2") or p.get("grantedTo")
        if granted:
            _identity(granted, ctx, m)
        for ident in p.get("grantedToIdentitiesV2") or p.get("grantedToIdentities") or []:
            _identity(ident, ctx, m)
    if ctx.org_domains == [] and m.flags & {"organization_link", "everyone"}:
        m.flags.add("org_unmapped")
    return m


def site_group_from_rest(gid: str, title: str, users: list[dict], ctx: Ctx) -> SiteGroup:
    """SharePoint REST /_api/web/sitegroups/getbyid(n)/users -> SiteGroup with member keys."""
    sg = SiteGroup(id=gid, title=title)
    keys: list[str] = []
    for u in users or []:
        ks = claim_keys(u.get("LoginName") or "", u.get("Email") or u.get("UserPrincipalName"), ctx, sg)
        if not ks or ks[0] in keys:
            continue
        keys.append(ks[0])  # one principal per member; its other address becomes an alias
        if ks[0].startswith("user:") and len(ks) > 1:
            sg.aliases[ks[0]] = ks[1:]
    sg.members = keys
    return sg
