"""SMB / NTFS file share connector (Windows file servers, NAS, Azure Files over SMB).

Walks the configured share paths over SMB 2/3 (smbprotocol), reads each changed file's security descriptor and
content, and maps the NTFS DACL to allow/deny ACL keys (smb.acl): AD users -> user:<upn>, AD groups ->
group:ad:<SID> with their nested members reported as `principal` records, Everyone-like SIDs -> the configured
domains, unresolvable SIDs -> nothing on allow and fail-closed on deny.

Change detection, decided from one directory listing per folder before any other request:
  revision = s1.<content>.<ChangeTime>.<acl digest>; content = hash(size, LastWriteTime, name).
  - content and ChangeTime equal to the known revision -> `unchanged` (no security descriptor read, no download)
  - content equal, ChangeTime moved (an ACL edit, a rename, an attribute change) -> read the security descriptor
    only; emit an `acl` record (permission update without download or re-embedding)
  - content changed -> security descriptor + download + extract -> `record`
  Every `full_acl_every_hours` (default 24) a walk re-reads every security descriptor regardless of ChangeTime.
Every sync is a full walk (SMB has no change feed): deletes are found per folder by comparing the listing with the
known source ids under it. Each walk first re-reports the AD groups seen before, so membership changes in AD reach
the identity graph even when no file changed. A walk is resumable: the checkpoint holds the folder stack and the
offset in the current folder.
"""
from __future__ import annotations

import bisect
import hashlib
import json
import os
import sys
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

from agentsearch_connectors import extract, textof
from agentsearch_connectors.smb import acl as aclmod
from agentsearch_connectors.smb import sd as sdmod
from agentsearch_connectors.smb.directory import DirectoryError, resolver_for
from agentsearch_connectors.smb.fs import FixtureFs, NotFound, SmbFs

LIST_CAP = 2000  # files listed per read call
REV = "s1"
FIXTURE_ENV = "AS_CONNECTOR_FIXTURES"

CONFIG_SCHEMA = {
    "type": "object",
    "required": ["server", "shares"],
    "properties": {
        "server": {"type": "string", "description": "file server host name"},
        "port": {"type": "string", "description": "SMB port (445)"},
        "shares": {"type": "string", "description": "comma-separated share paths: share or share/folder"},
        "username": {"type": "string"}, "password": {"type": "string"}, "domain": {"type": "string"},
        "encrypt": {"type": "string", "description": "require SMB 3 encryption (true/false)"},
        "ldap_url": {"type": "string"}, "ldap_user": {"type": "string"}, "ldap_password": {"type": "string"},
        "ldap_base_dn": {"type": "string"},
        "everyone_domains": {"type": "string", "description": "email domains 'Everyone' stands for"},
        "builtin_users_is_everyone": {"type": "string"},
        "full_acl_every_hours": {"type": "string"},
    },
}

DOCS = "https://learn.microsoft.com/en-us/windows-server/storage/file-server/file-server-smb-overview"
CHECKS = [
    {"id": "connect", "label": "The file server accepts the account"},
    {"id": "shares", "label": "Every share path can be listed"},
    {"id": "acl_read", "label": "Permissions (security descriptors) can be read"},
    {"id": "directory", "label": "Active Directory answers SID lookups"},
    {"id": "everyone", "label": "'Everyone' is mapped to your domains"},
]
MANIFEST = {
    "kind": "smb", "title": "Windows file shares (SMB)",
    "summary": "Files on Windows file servers, NAS and Azure Files shares, with their NTFS permissions.",
    "methods": [
        {"id": "credentials", "label": "Service account", "recommended": True,
         "description": "A read-only domain account reads the shares and their NTFS permissions; Active Directory "
                        "resolves the users and groups in those permissions.",
         "coverage": "The share paths you list, with NTFS permissions",
         "fields": [
             {"key": "server", "label": "File server", "type": "text", "required": True,
              "placeholder": "files01.corp.example.com",
              "help": "Host name of the file server (or the Azure Files account host).",
              "how_to_get": {"summary": "The server part of the share path, e.g. files01 in \\\\files01\\finance.",
                             "steps": [{"text": "In File Explorer, right-click the mapped drive and copy the network "
                                                "path; the server is the part after the two backslashes."}]}},
             {"key": "shares", "label": "Share paths", "type": "text", "required": True,
              "placeholder": "finance, projects/2026",
              "help": "Comma-separated: a share name, or share/folder to index only that folder.",
              "how_to_get": {"summary": "Share names as they appear under \\\\server\\.",
                             "steps": [{"text": "On the server, Computer Management, Shared Folders, Shares lists "
                                                "them."}]}},
             {"key": "username", "label": "Account", "type": "text", "required": True,
              "placeholder": "svc-agentsearch@corp.example.com",
              "help": "A domain account with read access to the files (Read & execute) and to their permissions.",
              "how_to_get": {"summary": "Create a dedicated service account in Active Directory.",
                             "steps": [{"text": "Create a user (e.g. svc-agentsearch) in Active Directory Users "
                                                "and Computers; give it Read & execute on the shares' folders, or add "
                                                "it to a group that has it. Backup Operators membership is not "
                                                "needed.", "url": DOCS}]}},
             {"key": "password", "label": "Account password", "type": "secret", "required": True,
              "help": "Stored encrypted; only the sync worker reads it.",
              "how_to_get": {"summary": "The password you set for the service account.",
                             "steps": [{"text": "Set it when you create the account; rotate it here when it "
                                                "changes."}]}},
             {"key": "ldap_url", "label": "Directory (LDAP) URL", "type": "text", "required": False,
              "placeholder": "ldaps://dc01.corp.example.com",
              "help": "A domain controller, so users and groups in the permissions can be named. Without it only "
                      "'Everyone' permissions are understood.",
              "how_to_get": {"summary": "Any domain controller of the domain, over LDAPS (636) or LDAP with "
                                        "StartTLS (389).",
                             "steps": [{"text": "Run nltest /dclist:<your domain> to list domain controllers.",
                                        "url": "https://learn.microsoft.com/en-us/windows-server/administration/"
                                               "windows-commands/nltest"}]}},
             {"key": "ldap_user", "label": "Directory account", "type": "text", "required": False,
              "placeholder": "svc-agentsearch@corp.example.com",
              "help": "Usually the same service account; any domain user can read the attributes needed.",
              "how_to_get": {"summary": "The service account's user principal name.",
                             "steps": [{"text": "Use the service account above."}]}},
             {"key": "ldap_password", "label": "Directory password", "type": "secret", "required": False,
              "how_to_get": {"summary": "The directory account's password.",
                             "steps": [{"text": "Same as the account password when you use the same account."}]}},
             {"key": "everyone_domains", "label": "Everyone means", "type": "text", "required": False,
              "placeholder": "corp.example.com",
              "help": "Email domains whose people 'Everyone', 'Authenticated Users' and 'Domain Users' stand for. "
                      "Only verified-domain members of this workspace get them. Leave empty to grant nothing for "
                      "those entries.",
              "how_to_get": {"summary": "Your organization's email domains.",
                             "steps": [{"text": "The part after @ in your colleagues' email addresses."}]}},
         ],
         "checks": CHECKS},
    ],
    "checks": CHECKS,
}


# ------------------------------------------------------------------------------------------------ helpers
def _fixture(config: dict) -> dict | None:
    """Test-only: a fixture file instead of a server, honoured only when AS_CONNECTOR_FIXTURES=1."""
    path = config.get("_fixture")
    if not path or os.environ.get(FIXTURE_ENV) != "1":
        return None
    with open(path) as f:
        return json.load(f)


def open_fs(config: dict, fixture: dict | None):
    return FixtureFs(fixture["fs"]) if fixture is not None and "fs" in fixture else SmbFs(config)


def share_roots(config: dict) -> list[str]:
    raw = config.get("shares")
    items = raw if isinstance(raw, list) else str(raw or "").replace(";", ",").split(",")
    out = []
    for x in items:
        p = str(x).strip().replace("\\", "/").strip("/")
        if p and ".." not in p.split("/") and p not in out:
            out.append(p)
    return out


def content_key(name: str, size: int, mtime: str) -> str:
    return hashlib.sha256(f"{name}\x00{size}\x00{mtime}".encode()).hexdigest()[:16]


def make_rev(content: str, ctime: str, acl_digest: str) -> str:
    return f"{REV}.{content}.{ctime}.{acl_digest}"


def parse_rev(rev: str | None) -> tuple[str, str, str] | None:
    if not rev or not rev.startswith(REV + "."):
        return None
    parts = rev.split(".", 1)[1]
    content, _, rest = parts.partition(".")
    ctime, _, digest = rest.rpartition(".")
    return content, ctime, digest


def _uri(server: str, rel: str) -> str:
    return f"file://{server}/{rel}"


def _skip(sid: str, name: str, uri: str, mime: str, reason: str, detail: str, rev: str | None) -> dict:
    print(f"skip {sid} {reason}: {detail}", file=sys.stderr)
    return {"type": "skip", "source_id": sid, "title": name, "uri": uri, "content_type": mime, "reason": reason,
            "detail": detail[:200], "revision": rev}


class Principals:
    """principal records for AD groups (members expanded, nested) and users with a second address; each once per
    call."""

    def __init__(self, mapper: aclmod.Mapper):
        self.mapper, self.done_groups, self.done_users = mapper, set(), set()
        self.known_groups: set[str] = set()

    def user(self, r: aclmod.Resolved) -> Iterator[dict]:
        keys = aclmod.user_keys(r)
        if len(keys) > 1 and r.sid not in self.done_users:
            self.done_users.add(r.sid)
            yield {"type": "principal", "kind": "user", "key": keys[0], "alias_keys": keys[1:],
                   "external_id": r.sid, "display_name": r.name}

    def groups(self, sids: set[str]) -> Iterator[dict]:
        queue = sorted(s for s in sids if s not in self.done_groups)
        while queue:
            sid = queue.pop()
            if sid in self.done_groups:
                continue
            self.done_groups.add(sid)
            r = self.mapper.resolve(sid)
            if r.kind != "group":
                self.known_groups.discard(sid)
                continue
            members: list[str] = []
            for mem in self.mapper.resolver.members(sid):
                if mem.kind == "user":
                    keys = aclmod.user_keys(mem)
                    if keys:
                        members.append(keys[0])
                        yield from self.user(mem)
                elif mem.kind == "group":
                    members.append(aclmod.group_key(mem.sid))
                    if mem.sid not in self.done_groups:
                        queue.append(mem.sid)
            self.known_groups.add(sid)
            yield {"type": "principal", "kind": "group", "key": aclmod.group_key(sid), "external_id": sid,
                   "display_name": r.name, "members": sorted(set(members))}


# ------------------------------------------------------------------------------------------------ ops
def spec(_: dict) -> Iterator[dict]:
    yield {"type": "spec", "config_schema": CONFIG_SCHEMA, "manifest": MANIFEST}


def read(payload: dict) -> Iterator[dict]:
    """Checkpoint: {walk: {stack: [[folder, offset]...], full_acl, started} | null, last_full_acl, groups: [SID]}.
    Stats: listed, fetched, unchanged, downloaded, sd_reads, acl_updates, deleted, principals, unresolved."""
    config = payload["config"]
    cp = payload.get("checkpoint") or {}
    max_records = int(payload.get("max_records") or 200)
    known: dict[str, str] = payload.get("known") or {}
    fixture = _fixture(config)
    fs = open_fs(config, fixture)
    resolver = resolver_for(config, fixture)
    mapper = aclmod.Mapper(resolver, aclmod.Policy.from_config(config))
    prin = Principals(mapper)
    prin.known_groups = set(cp.get("groups") or [])
    server = fixture["fs"].get("server", "fixture") if fixture and "fs" in fixture \
        else str(config["server"]).strip("\\/")
    stats = {k: 0 for k in ("listed", "fetched", "unchanged", "downloaded", "sd_reads", "acl_updates", "deleted",
                            "principals", "unresolved")}
    now = datetime.now(UTC)
    walk = cp.get("walk")
    last_full = cp.get("last_full_acl")
    if walk is None:
        hours = float(config.get("full_acl_every_hours") or 24)
        full = last_full is None or now - datetime.fromisoformat(last_full) >= timedelta(hours=hours)
        walk = {"stack": [[r, 0] for r in reversed(share_roots(config))], "full_acl": full, "started": now.isoformat()}
        for rec in prin.groups(set(prin.known_groups)):  # refresh memberships of every group seen before
            stats["principals"] += 1
            yield rec
    known_sorted = sorted(known)

    def under(prefix: str) -> list[str]:
        i = bisect.bisect_left(known_sorted, prefix)
        out = []
        while i < len(known_sorted) and known_sorted[i].startswith(prefix):
            out.append(known_sorted[i])
            i += 1
        return out

    def deletes(sids: list[str]) -> Iterator[dict]:
        for s in sids:
            stats["deleted"] += 1
            yield {"type": "delete", "source_id": s}

    stop = False
    try:
        while walk["stack"] and not stop:
            folder, off = walk["stack"][-1]
            try:
                entries = fs.listdir(folder)
            except NotFound:
                walk["stack"].pop()
                yield from deletes(under(folder + "/"))
                continue
            if off == 0:
                names = {e.name for e in entries}
                yield from deletes([k for k in under(folder + "/")
                                    if k[len(folder) + 1:].split("/", 1)[0] not in names])
            i = off
            while i < len(entries):
                e = entries[i]
                i += 1
                if e.is_dir:
                    continue
                for rec in _file(fs, mapper, prin, server, f"{folder}/{e.name}", e, known, walk["full_acl"], stats):
                    yield rec
                if stats["fetched"] >= max_records or stats["listed"] >= LIST_CAP:
                    stop = True
                    break
            if stop and i < len(entries):
                walk["stack"][-1] = [folder, i]
                break
            walk["stack"].pop()
            subdirs = [f"{folder}/{e.name}" for e in entries if e.is_dir]
            walk["stack"].extend([d, 0] for d in reversed(subdirs))
    finally:
        fs.close()
    done = not walk["stack"]
    if done:
        if walk["full_acl"]:
            last_full = now.isoformat()
        walk = None
    yield {"type": "checkpoint", "done": done, "stats": stats,
           "checkpoint": {"walk": walk, "last_full_acl": last_full, "groups": sorted(prin.known_groups)}}


def _file(fs, mapper: aclmod.Mapper, prin: Principals, server: str, rel: str, e, known: dict, full_acl: bool,
          stats: dict) -> Iterator[dict]:
    stats["listed"] += 1
    mime = textof.mime_for(e.name)
    uri = _uri(server, rel)
    content = content_key(e.name, e.size, e.mtime)
    prev = parse_rev(known.get(rel))
    same_content = prev is not None and prev[0] == content
    try:
        kind = textof.precheck(e.name, mime, e.size)
    except extract.Skip as s:  # decided from the listing: no security descriptor, no download
        rev = make_rev(content, e.ctime, "-")
        if same_content and known.get(rel) == rev:
            stats["unchanged"] += 1
            yield {"type": "unchanged", "source_id": rel, "revision": rev}
        else:
            stats["fetched"] += 1
            yield _skip(rel, e.name, uri, mime, s.reason, s.detail, rev)
        return
    if same_content and prev[1] == e.ctime and not full_acl:
        stats["unchanged"] += 1
        yield {"type": "unchanged", "source_id": rel, "revision": known[rel]}
        return
    try:
        desc = sdmod.parse(fs.read_sd(rel))
    except sdmod.SDError as err:  # an unreadable descriptor: fail closed, the file is not indexed
        stats["fetched"] += 1
        yield _skip(rel, e.name, uri, mime, "unreadable", f"security descriptor: {err}", None)
        return
    stats["sd_reads"] += 1
    m = mapper.map(desc)
    stats["unresolved"] += len(m.unresolved)
    for r in m.users.values():
        for rec in prin.user(r):
            stats["principals"] += 1
            yield rec
    for rec in prin.groups(m.groups):
        stats["principals"] += 1
        yield rec
    rev = make_rev(content, e.ctime, m.digest())
    allow, deny = sorted(m.allow), sorted(m.deny)
    if same_content:
        if prev[2] == m.digest() and prev[1] == e.ctime:
            stats["unchanged"] += 1
            yield {"type": "unchanged", "source_id": rel, "revision": known[rel]}
        else:
            stats["acl_updates"] += 1
            yield {"type": "acl", "source_id": rel, "acl": allow, "acl_deny": deny, "revision": rev}
        return
    stats["fetched"] += 1
    try:
        data = fs.read(rel)
        stats["downloaded"] += 1
        text, title = textof.text_of(e.name, mime, data, kind)
    except extract.Skip as s:
        yield _skip(rel, e.name, uri, mime, s.reason, s.detail, rev)
        return
    except (OSError, ValueError) as err:  # one unreadable file (locked, vanished) is skipped, retried next sync
        yield _skip(rel, e.name, uri, mime, "fetch_failed", f"{type(err).__name__}: {err}", None)
        return
    doc: dict[str, Any] = {"source_id": rel, "title": title, "uri": uri, "text": text,
                           "source_updated_at": e.mtime or None, "acl": allow, "content_type": mime,
                           "revision": rev}
    if deny:
        doc["acl_deny"] = deny
    if m.flags:
        doc["flags"] = sorted(m.flags)
    yield {"type": "record", "doc": doc}


# ------------------------------------------------------------------------------------------------ diagnose
class _Fail(Exception):
    def __init__(self, message: str, status: str = "fail"):
        super().__init__(message)
        self.message, self.status = message, status


def diagnose(payload: dict) -> Iterator[dict]:
    config = payload.get("config") or {}
    fixture = _fixture(config)
    state: dict[str, Any] = {}
    stopped = False
    for chk in CHECKS:
        rec = {"type": "diagnostic", "id": chk["id"], "label": chk["label"]}
        if stopped:
            yield {**rec, "status": "skipped", "message": ""}
            continue
        try:
            msg = _run_check(chk["id"], config, fixture, state)
            yield {**rec, "status": "ok" if msg[0] else "skipped", "message": msg[1]}
        except _Fail as f:
            stopped = True
            yield {**rec, "status": f.status, "message": f.message}
        except Exception as e:
            stopped = True
            yield {**rec, "status": "fail", "message": f"{type(e).__name__}: {e}"[:300]}
    if "fs" in state:
        state["fs"].close()


def _run_check(cid: str, config: dict, fixture: dict | None, state: dict) -> tuple[bool, str]:
    if cid == "connect":
        if not config.get("server") and (fixture is None or "fs" not in fixture):
            raise _Fail("Enter the file server")
        try:
            state["fs"] = open_fs(config, fixture)
        except ConnectionError as e:
            low = str(e).lower()
            if "logon" in low or "password" in low or "access_denied" in low or "0xc000006d" in low:
                raise _Fail("The file server refused the account or password") from None
            raise _Fail(f"Cannot reach the file server: {e}") from None
        return True, "Connected"
    fs = state["fs"]
    roots = share_roots(config)
    if cid == "shares":
        if not roots:
            raise _Fail("Enter at least one share")
        for r in roots:
            try:
                fs.listdir(r)
            except NotFound:
                raise _Fail(f"{r} does not exist on the server") from None
            except OSError as e:
                raise _Fail(f"{r} cannot be listed: {e}") from None
        return True, f"{len(roots)} share path(s) listed"
    if cid == "acl_read":
        for r in roots:
            try:
                sdmod.parse(fs.read_sd(r))
            except (OSError, sdmod.SDError) as e:
                raise _Fail(f"Cannot read the permissions of {r}: the account needs Read permissions "
                            f"(READ_CONTROL) ({type(e).__name__})") from None
        return True, "Permissions readable"
    if cid == "directory":
        if fixture is None and not config.get("ldap_url"):
            return False, ("No directory configured: users and groups in permissions grant nothing and deny "
                           "entries for them hide the file. Add the LDAP URL.")
        try:
            doms = resolver_for(config, fixture).domain_sids()
        except DirectoryError as e:
            raise _Fail(str(e)) from None
        return True, f"Domain {', '.join(sorted(doms)) or '(no domain SID)'}"
    if cid == "everyone":
        doms = aclmod.split_list(config.get("everyone_domains"))
        if not doms:
            return False, "'Everyone' entries grant nothing until you name your email domains."
        return True, f"'Everyone' means members of {', '.join(doms)}"
    raise _Fail(f"unknown check {cid}")


def check(payload: dict) -> Iterator[dict]:
    diags = list(diagnose(payload))
    bad = next((d for d in diags if d["status"] not in ("ok", "skipped")), None)
    yield {"type": "check", "ok": bad is None, "message": bad["message"] if bad else ""}


def verify(payload: dict) -> Iterator[dict]:
    """Live re-check of one file for one user: the file's DACL now, evaluated like Windows against the user's
    token from AD (user SID + tokenGroups + Everyone-like SIDs). Without a directory: unsupported."""
    config = payload["config"]
    fixture = _fixture(config)
    rel = payload["source_id"]
    resolver = resolver_for(config, fixture)
    fs = open_fs(config, fixture)
    try:
        folder, _, name = rel.rpartition("/")
        try:
            entry = next((e for e in fs.listdir(folder) if e.name == name and not e.is_dir), None)
        except NotFound:
            entry = None
        if entry is None:
            yield {"type": "verify", "outcome": "missing", "content_hash": None}
            return
        user = resolver.user_by_email(payload.get("user_email") or "")
        if user is None:
            yield {"type": "verify", "outcome": "unsupported", "content_hash": None}
            return
        policy = aclmod.Policy.from_config(config)
        token = {user.sid, *resolver.sid_history(user.sid), *resolver.token_groups(user.sid), *aclmod.BROAD}
        token |= {f"{d}-513" for d in resolver.domain_sids()}
        if policy.builtin_users_is_everyone:
            token.add(aclmod.BUILTIN_USERS)
        ok = aclmod.windows_can_read(sdmod.parse(fs.read_sd(rel)), token)
        h = hashlib.sha256(content_key(entry.name, entry.size, entry.mtime).encode()).hexdigest()
        exp = payload.get("content_hash")
        outcome = "denied" if not ok else ("changed" if exp and exp != h else "ok")
        yield {"type": "verify", "outcome": outcome, "content_hash": h}
    finally:
        fs.close()


HANDLERS = {"spec": spec, "check": check, "diagnose": diagnose, "read": read, "verify": verify}
