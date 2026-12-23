"""SID lookups for the SMB connector: Active Directory over LDAP (ldap3), and a static directory for tests.

LdapResolver (read-only; any domain account can read these attributes by default):
- domain SID: objectSid of the defaultNamingContext object (rootDSE).
- resolve(sid): (|(objectSid=<sid>)(sIDHistory=<sid>)) under the base DN (AD accepts the S-1-... string form in
  filters). objectClass computer -> computer, user/inetOrgPerson -> user (userPrincipalName, mail), group -> group,
  foreignSecurityPrincipal or no match outside our domain -> unknown, no match inside our domain -> not_found
  (a deleted account: no token can carry the SID any more).
- members(group): direct members via (memberOf=<group DN>) plus (primaryGroupID=<rid>) for groups of our domain
  (primary-group membership is not in the `member` attribute), paged.
- token_groups(user): the constructed tokenGroups attribute (transitive security groups), for `verify`.
Every LDAP failure raises: the batch fails and is retried, rather than mapping SIDs as unknown while the directory
is unreachable.
"""
from __future__ import annotations

from typing import Any

from agentsearch_connectors.smb.acl import Resolved
from agentsearch_connectors.smb.sd import parse_sid


class DirectoryError(RuntimeError):
    pass


class StaticResolver:
    """In-memory directory: {"domain_sids": [...], "objects": {sid: {"kind", "upn", "mail", "name",
    "members": [sid...], "sid_history": [sid...]}}}. Used by fixtures and tests."""

    def __init__(self, data: dict):
        self.domains = set(data.get("domain_sids") or [])
        self.objects: dict[str, dict] = data.get("objects") or {}
        self.history = {h: sid for sid, o in self.objects.items() for h in o.get("sid_history") or []}

    def _obj(self, sid: str) -> tuple[str, dict] | None:
        if sid in self.objects:
            return sid, self.objects[sid]
        if sid in self.history:
            real = self.history[sid]
            return real, self.objects[real]
        return None

    def resolve(self, sid: str) -> Resolved:
        hit = self._obj(sid)
        if hit is None:
            return Resolved(sid, "not_found" if sid.rsplit("-", 1)[0] in self.domains else "unknown")
        _, o = hit
        return Resolved(sid, o.get("kind", "unknown"), o.get("upn"), o.get("mail"), o.get("name"))

    def members(self, group_sid: str) -> list[Resolved]:
        hit = self._obj(group_sid)
        if hit is None:
            return []
        return [self.resolve(m) for m in hit[1].get("members") or []]

    def domain_sids(self) -> set[str]:
        return set(self.domains)

    def user_by_email(self, email: str) -> Resolved | None:
        e = email.strip().lower()
        for sid, o in self.objects.items():
            if o.get("kind") == "user" and e in {(o.get("upn") or "").lower(), (o.get("mail") or "").lower()}:
                return self.resolve(sid)
        return None

    def sid_history(self, sid: str) -> set[str]:
        return set((self.objects.get(sid) or {}).get("sid_history") or [])

    def token_groups(self, user_sid: str) -> set[str]:
        parents: dict[str, set[str]] = {}
        for sid, o in self.objects.items():
            for m in o.get("members") or []:
                parents.setdefault(m, set()).add(sid)
        seen, stack = set(), [user_sid]
        while stack:
            for g in parents.get(stack.pop(), ()):
                if g not in seen:
                    seen.add(g)
                    stack.append(g)
        return seen


def _sid(v: Any) -> str | None:
    if isinstance(v, bytes):
        return parse_sid(v)[0]
    if isinstance(v, str) and v.startswith("S-1-"):
        return v
    return None


def _first(v: Any) -> Any:
    if isinstance(v, list):
        return v[0] if v else None
    return v


class LdapResolver:
    ATTRS = ["objectSid", "objectClass", "userPrincipalName", "mail", "sAMAccountName", "distinguishedName"]

    def __init__(self, config: dict, connection: Any = None):
        self.config = config
        self.conn = connection or self._connect(config)
        self.base = config.get("ldap_base_dn") or self._default_nc()
        self._domains: set[str] | None = None
        self._dn: dict[str, str] = {}

    @staticmethod
    def _connect(config: dict) -> Any:
        import ldap3

        url = str(config["ldap_url"])
        server = ldap3.Server(url, get_info=ldap3.NONE, connect_timeout=15)
        try:
            conn = ldap3.Connection(server, user=config.get("ldap_user"), password=config.get("ldap_password"),
                                    authentication=ldap3.NTLM if "\\" in str(config.get("ldap_user") or "")
                                    else ldap3.SIMPLE, receive_timeout=60, raise_exceptions=True,
                                    auto_bind=ldap3.AUTO_BIND_TLS_BEFORE_BIND if url.startswith("ldap://")
                                    and config.get("ldap_starttls", True) not in (False, "false", "0")
                                    else ldap3.AUTO_BIND_NO_TLS)
        except Exception as e:
            raise DirectoryError(f"LDAP bind failed: {type(e).__name__}: {e}") from None
        return conn

    def _search(self, base: str, flt: str, attrs: list[str], scope: str = "SUBTREE") -> list[dict]:
        try:
            gen = self.conn.extend.standard.paged_search(base, flt, search_scope=scope, attributes=attrs,
                                                        paged_size=500, generator=True)
            return [e for e in gen if e.get("type", "searchResEntry") == "searchResEntry"]
        except Exception as e:
            raise DirectoryError(f"LDAP search failed: {type(e).__name__}: {e}") from None

    def _default_nc(self) -> str:
        res = self._search("", "(objectClass=*)", ["defaultNamingContext"], scope="BASE")
        nc = _first((res[0].get("attributes") or {}).get("defaultNamingContext")) if res else None
        if not nc:
            raise DirectoryError("cannot read defaultNamingContext; set the base DN")
        return str(nc)

    def domain_sids(self) -> set[str]:
        if self._domains is None:
            res = self._search(self.base, "(objectClass=domain)", ["objectSid"], scope="BASE")
            sid = _sid(_first((res[0].get("attributes") or {}).get("objectSid"))) if res else None
            self._domains = {sid} if sid else set()
        return set(self._domains)

    def _to_resolved(self, sid: str, attrs: dict) -> Resolved:
        classes = {str(c).lower() for c in (attrs.get("objectClass") or [])}
        upn, mail = _first(attrs.get("userPrincipalName")), _first(attrs.get("mail"))
        name = _first(attrs.get("sAMAccountName"))
        if "computer" in classes:
            kind = "computer"
        elif "group" in classes:
            kind = "group"
        elif "user" in classes or "inetorgperson" in classes:
            kind = "user"
        else:  # foreignSecurityPrincipal and anything else we cannot name
            kind = "unknown"
        return Resolved(sid, kind, str(upn) if upn else None, str(mail) if mail else None,
                        str(name) if name else None)

    def resolve(self, sid: str) -> Resolved:
        res = self._search(self.base, f"(|(objectSid={sid})(sIDHistory={sid}))", self.ATTRS)
        if not res:
            return Resolved(sid, "not_found" if sid.rsplit("-", 1)[0] in self.domain_sids() else "unknown")
        attrs = res[0].get("attributes") or {}
        self._dn[sid] = str(res[0].get("dn") or _first(attrs.get("distinguishedName")) or "")
        return self._to_resolved(_sid(_first(attrs.get("objectSid"))) or sid, attrs)

    def members(self, group_sid: str) -> list[Resolved]:
        dn = self._dn.get(group_sid)
        if dn is None:
            if self.resolve(group_sid).kind != "group":
                return []
            dn = self._dn[group_sid]
        flt = f"(memberOf={_escape(dn)})"
        dom, _, rid = group_sid.rpartition("-")
        if dom in self.domain_sids():
            flt = f"(|{flt}(primaryGroupID={rid}))"
        out = []
        for e in self._search(self.base, flt, self.ATTRS):
            attrs = e.get("attributes") or {}
            sid = _sid(_first(attrs.get("objectSid")))
            if sid:
                out.append(self._to_resolved(sid, attrs))
        return out

    def user_by_email(self, email: str) -> Resolved | None:
        e = _escape(email.strip())
        res = self._search(self.base, f"(&(objectClass=user)(|(userPrincipalName={e})(mail={e})))", self.ATTRS)
        if not res:
            return None
        attrs = res[0].get("attributes") or {}
        sid = _sid(_first(attrs.get("objectSid")))
        return self._to_resolved(sid, attrs) if sid else None

    def sid_history(self, sid: str) -> set[str]:
        res = self._search(self.base, f"(objectSid={sid})", ["sIDHistory"])
        vals = (res[0].get("attributes") or {}).get("sIDHistory") or [] if res else []
        return {s for s in (_sid(v) for v in (vals if isinstance(vals, list) else [vals])) if s}

    def token_groups(self, user_sid: str) -> set[str]:
        res = self._search(self.base, f"(objectSid={user_sid})", ["distinguishedName"])
        if not res:
            return set()
        dn = str(res[0].get("dn"))
        tg = self._search(dn, "(objectClass=*)", ["tokenGroups"], scope="BASE")
        vals = (tg[0].get("attributes") or {}).get("tokenGroups") or [] if tg else []
        return {s for s in (_sid(v) for v in vals) if s}


def _escape(v: str) -> str:
    """RFC 4515 filter escaping."""
    out = []
    for ch in v:
        if ch in "*()\\\x00":
            out.append("\\%02x" % ord(ch))
        else:
            out.append(ch)
    return "".join(out)


def resolver_for(config: dict, fixture: dict | None = None):
    from agentsearch_connectors.smb.acl import NoResolver

    if fixture is not None and fixture.get("directory") is not None:
        return StaticResolver(fixture["directory"])
    if config.get("ldap_url"):
        return LdapResolver(config)
    return NoResolver()
