"""NTFS DACL -> agentsearch ACL keys (allow, deny), never wider than Windows.

Windows decides access by walking the DACL in order; the first ACE that names a SID in the user's token and the
FILE_READ_DATA bit decides (canonical order puts explicit deny, explicit allow, inherited deny, inherited allow).
agentsearch evaluates (allow ∩ P ≠ ∅) ∧ (deny ∩ P = ∅): deny wins regardless of order. Every flattening below can
only remove access Windows would grant, never add access Windows would refuse:

- ACEs flagged INHERIT_ONLY do not apply to the file itself: ignored. Inherited ACEs are already materialised on
  the file by NTFS (a protected DACL simply has none), so the file's own DACL is the effective one.
- An allow ACE counts when it grants FILE_READ_DATA (or GENERIC_READ / GENERIC_ALL); a deny ACE counts when it
  denies any of those bits.
- A null DACL grants everyone (mapped like Everyone); an empty DACL grants nobody.
- SIDs:
  user (AD)          -> user:<upn> (+ user:<mail> when it differs; both name the same person)
  group (AD)         -> group:ad:<SID>; the connector also reports the group's members (nested) as principal
                        records, so the identity graph expands it
  Everyone, Authenticated Users, NETWORK, Domain Users of a configured domain, (BUILTIN\\Users if configured)
                     -> allow: domain:<d> for each configured `everyone_domains` entry (granted by the backend only
                        to human members of an operator-verified domain); deny: `public` (hides the file from all)
  BUILTIN local group (Administrators, Backup Operators, ...; members are local to the file server)
                     -> allow: ignored (grants nothing); deny: fail closed like an unknown SID
  never a person     (SYSTEM, LOCAL/NETWORK SERVICE, CREATOR OWNER/GROUP, INTERACTIVE, services, app packages)
                     -> ignored for allow and deny (no agentsearch user can hold them over SMB)
  OWNER RIGHTS       -> the owner's mapping
  not found          (a SID of the configured domain with no object and no sIDHistory: a deleted account)
                     -> ignored (no token can carry it any more)
  unknown            (foreign/local SID, builtin local group, no directory configured)
                     -> allow: the key group:ad:<SID>, which no principal answers to (grants nothing; listed in the
                        admin "unresolved principals" report); deny: `public` + group:ad:<SID> (fail closed: the
                        file is hidden from everyone until the SID resolves)
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Protocol

from agentsearch_connectors.smb import sd as sdmod

EVERYONE = "S-1-1-0"
AUTHENTICATED_USERS = "S-1-5-11"
NETWORK = "S-1-5-2"
BUILTIN_USERS = "S-1-5-32-545"
OWNER_RIGHTS = "S-1-3-4"
BUILTIN_PREFIX = "S-1-5-32-"
BROAD = {EVERYONE, AUTHENTICATED_USERS, NETWORK}
NEVER_A_USER = {
    "S-1-5-18",  # SYSTEM
    "S-1-5-19",  # LOCAL SERVICE
    "S-1-5-20",  # NETWORK SERVICE
    "S-1-3-0",  # CREATOR OWNER (a template for inheritance)
    "S-1-3-1",  # CREATOR GROUP
    "S-1-5-4",  # INTERACTIVE: never present on an SMB (network) logon
    "S-1-5-6",  # SERVICE
    "S-1-5-9",  # ENTERPRISE DOMAIN CONTROLLERS
    "S-1-5-10",  # PRINCIPAL SELF
    "S-1-5-12",  # RESTRICTED
}
NEVER_A_USER_PREFIXES = ("S-1-5-80-", "S-1-15-", "S-1-16-", "S-1-5-82-", "S-1-5-83-", "S-1-5-90-", "S-1-5-96-")
PUBLIC = "public"


@dataclass(frozen=True)
class Resolved:
    """kind: user | group | computer | not_found | unknown."""
    sid: str
    kind: str
    upn: str | None = None
    mail: str | None = None
    name: str | None = None


class SidResolver(Protocol):
    def resolve(self, sid: str) -> Resolved: ...

    def members(self, group_sid: str) -> list[Resolved]: ...

    def domain_sids(self) -> set[str]: ...

    def user_by_email(self, email: str) -> Resolved | None: ...

    def token_groups(self, user_sid: str) -> set[str]: ...

    def sid_history(self, sid: str) -> set[str]: ...


class NoResolver:
    """No directory configured: every domain SID is unknown (allow narrows, deny fails closed)."""

    def resolve(self, sid: str) -> Resolved:
        return Resolved(sid, "unknown")

    def members(self, group_sid: str) -> list[Resolved]:
        return []

    def domain_sids(self) -> set[str]:
        return set()

    def user_by_email(self, email: str) -> Resolved | None:
        return None

    def token_groups(self, user_sid: str) -> set[str]:
        return set()

    def sid_history(self, sid: str) -> set[str]:
        return set()


@dataclass
class Policy:
    everyone_domains: list[str] = field(default_factory=list)  # email domains that "Everyone" means
    builtin_users_is_everyone: bool = False

    @classmethod
    def from_config(cls, config: dict) -> "Policy":
        return cls(everyone_domains=split_list(config.get("everyone_domains")),
                   builtin_users_is_everyone=str(config.get("builtin_users_is_everyone") or "").lower()
                   in ("1", "true", "yes", "on"))


def split_list(v) -> list[str]:
    if v is None:
        return []
    items = v if isinstance(v, list) else str(v).replace(";", ",").replace("\n", ",").split(",")
    return [x.strip().lower() for x in items if x and x.strip()]


def user_keys(r: Resolved) -> list[str]:
    out = []
    for a in (r.upn, r.mail):
        if a and "@" in a:
            k = f"user:{a.strip().lower()}"
            if k not in out:
                out.append(k)
    return out


def group_key(sid: str) -> str:
    return f"group:ad:{sid}"


@dataclass
class Mapped:
    allow: set[str] = field(default_factory=set)
    deny: set[str] = field(default_factory=set)
    unresolved: set[str] = field(default_factory=set)
    groups: set[str] = field(default_factory=set)  # resolved group SIDs to report with their members
    users: dict[str, Resolved] = field(default_factory=dict)  # resolved users met (for alias principal records)
    flags: set[str] = field(default_factory=set)

    def digest(self) -> str:
        parts = sorted(self.allow) + ["!"] + sorted(self.deny)
        return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:16]


def _is_never(sid: str) -> bool:
    return sid in NEVER_A_USER or sid.startswith(NEVER_A_USER_PREFIXES)


def _broad(sid: str, resolver: SidResolver, policy: Policy) -> bool:
    if sid in BROAD:
        return True
    if sid == BUILTIN_USERS and policy.builtin_users_is_everyone:
        return True
    if sid.endswith("-513") and sid.rsplit("-", 1)[0] in resolver.domain_sids():  # Domain Users of our domain
        return True
    return False


class Mapper:
    """Maps DACLs with a per-run cache of SID resolutions."""

    def __init__(self, resolver: SidResolver, policy: Policy):
        self.resolver, self.policy = resolver, policy
        self.cache: dict[str, Resolved] = {}
        self.partial_cache: dict[str, bool] = {}

    def resolve(self, sid: str) -> Resolved:
        if sid not in self.cache:
            self.cache[sid] = self.resolver.resolve(sid)
        return self.cache[sid]

    def partial(self, group_sid: str) -> bool:
        """True when the group's transitive membership holds a member the directory cannot name (a foreign
        security principal, a user without an address): a deny on it cannot be expressed exactly."""
        if group_sid in self.partial_cache:
            return self.partial_cache[group_sid]
        self.partial_cache[group_sid] = False  # cycles terminate
        bad = False
        for mem in self.resolver.members(group_sid):
            if mem.kind == "group":
                bad = bad or self.partial(mem.sid)
            elif mem.kind == "user":
                bad = bad or not user_keys(mem)
            elif mem.kind not in ("computer", "not_found"):
                bad = True
        self.partial_cache[group_sid] = bad
        return bad

    def map(self, desc: sdmod.SecurityDescriptor) -> Mapped:
        m = Mapped()
        if desc.dacl is None:  # null DACL: no protection
            m.flags.add("null_dacl")
            self._grant(m, EVERYONE, desc)
            return m
        for ace in desc.dacl:
            if not ace.applies_to_object or not ace.reads:
                continue
            if ace.allow:
                self._grant(m, ace.sid, desc)
            elif ace.deny:
                self._deny(m, ace.sid, desc)
        m.allow -= m.deny
        return m

    def _grant(self, m: Mapped, sid: str, desc: sdmod.SecurityDescriptor) -> None:
        if sid == OWNER_RIGHTS:
            if desc.owner:
                self._grant(m, desc.owner, desc)
            return
        if _is_never(sid):
            return
        if _broad(sid, self.resolver, self.policy):
            m.allow.update(f"domain:{d}" for d in self.policy.everyone_domains)
            if not self.policy.everyone_domains:
                m.flags.add("everyone_unmapped")
            return
        if sid.startswith(BUILTIN_PREFIX):  # server-local groups (Administrators, Backup Operators): not mapped
            return
        r = self.resolve(sid)
        if r.kind == "user":
            keys = user_keys(r)
            m.allow.update(keys)
            if keys:
                m.users[sid] = r
            else:
                m.unresolved.add(sid)
        elif r.kind == "group":
            m.allow.add(group_key(sid))
            m.groups.add(sid)
        elif r.kind in ("not_found", "computer"):
            return
        else:
            m.allow.add(group_key(sid))
            m.unresolved.add(sid)

    def _deny(self, m: Mapped, sid: str, desc: sdmod.SecurityDescriptor) -> None:
        if sid == OWNER_RIGHTS:
            if desc.owner:
                self._deny(m, desc.owner, desc)
            else:
                m.deny.add(PUBLIC)
            return
        if _is_never(sid):
            return
        if _broad(sid, self.resolver, self.policy):
            m.deny.add(PUBLIC)
            return
        r = self.resolve(sid)
        if r.kind == "user" and user_keys(r):
            m.deny.update(user_keys(r))
            m.users[sid] = r
        elif r.kind == "group":
            m.deny.add(group_key(sid))
            m.groups.add(sid)
            if self.partial(sid):  # some members cannot be named: whoever they are must not read it
                m.deny.add(PUBLIC)
                m.flags.add("deny_partial_group")
        elif r.kind in ("not_found", "computer"):
            return
        else:  # cannot tell who carries this SID: fail closed
            m.deny.update({PUBLIC, group_key(sid)})
            m.unresolved.add(sid)
            m.flags.add("deny_unresolved")


def windows_can_read(desc: sdmod.SecurityDescriptor, token: set[str], owner_sid: str | None = None) -> bool:
    """Reference access check for FILE_READ_DATA (MS-DTYP 2.5.3.2, simplified to one bit): the first applicable ACE
    in DACL order whose SID is in the token and that names a read bit decides. Used by tests and `verify`."""
    if desc.dacl is None:
        return True
    for ace in desc.dacl:
        if not ace.applies_to_object or not ace.reads:
            continue
        sid = desc.owner if ace.sid == OWNER_RIGHTS else ace.sid
        if sid in token or (ace.sid == OWNER_RIGHTS and owner_sid and owner_sid in token):
            return ace.allow
    return False
