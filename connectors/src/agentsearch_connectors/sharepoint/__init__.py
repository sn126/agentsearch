"""SharePoint Online and OneDrive for Business connector (Microsoft Graph v1.0, app-only).

Discovery: the admin chooses the scope: every site (`sites` = all; Sites.Read.All), a list of site URLs (works
with Sites.Selected), and optionally every user's OneDrive. Each site's document libraries are drives.

Change detection before download, per drive, with driveItem delta:
  GET /drives/{id}/root/delta (Prefer: deltashowremovedasdeleted, deltashowsharingchanges), paged by
  @odata.nextLink, ending in an @odata.deltaLink kept in the checkpoint; the next sync asks only for what changed.
  For each changed file the permissions are fetched (JSON batching, 20 per request) and mapped (sharepoint.perms);
  revision = g1.<content>.<acl digest>, content = hash(cTag, size, name):
  - same content and ACL as the known revision -> `unchanged` (no download)
  - same content, other ACL -> `acl` record (permission update, no download, no re-embedding)
  - new content -> download (/content, size-capped) + extract -> `record`
  A folder whose permissions changed (sharedChanged) has its subtree re-read for permissions, because files that
  inherit do not appear in delta. A deleted item that is not a known file (a folder) triggers a presence sweep of
  the drive (ids only) to delete files that vanished with it. Every `full_reconcile_hours` (default 168) a round
  re-enumerates every drive from scratch (permissions of every file re-read; content still compared by revision)
  and sweeps it: the safety net for anything the change feed missed.
SharePoint groups (site groups) are expanded through SharePoint REST (certificate credentials only) and reported
as `principal` records; each round first re-reports the groups seen before so membership changes propagate.
Throttling, paging, batching: sharepoint.graph.
"""
from __future__ import annotations

import hashlib
import json
import sys
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote, urlparse

from agentsearch_connectors import extract, textof
from agentsearch_connectors.sharepoint import perms as pm
from agentsearch_connectors.sharepoint.graph import AuthError, Graph, GraphError, Throttled

LIST_CAP = 2000
REV = "g1"
SELECT = "id,name,file,folder,package,size,cTag,eTag,lastModifiedDateTime,webUrl,parentReference,deleted,root"
DELTA_PREFER = "deltashowremovedasdeleted, deltashowsharingchanges"
PERM_BATCH = 20
SG_CACHE_MAX = 5000  # members of one site group kept in the checkpoint for the round

GRAPH_APP_PERMISSIONS = ["Sites.Read.All", "Files.Read.All", "GroupMember.Read.All", "User.Read.All"]
SHAREPOINT_APP_PERMISSIONS = ["Sites.Read.All"]
ENTRA = "https://entra.microsoft.com"
APP_REG_URL = f"{ENTRA}/#view/Microsoft_AAD_RegisteredApps/CreateApplicationBlade"
CONFIG_SCHEMA = {
    "type": "object",
    "required": ["tenant_id", "client_id"],
    "properties": {
        "tenant_id": {"type": "string"}, "client_id": {"type": "string"},
        "client_secret": {"type": "string"}, "certificate_pem": {"type": "string"},
        "cloud": {"type": "string", "description": "global | usgov | usgov-dod | china"},
        "sites": {"type": "string", "description": "all, or comma-separated site URLs"},
        "include_onedrive": {"type": "string"}, "org_domains": {"type": "string"},
        "anonymous_links": {"type": "string", "description": "exclude (default) | organization"},
        "full_reconcile_hours": {"type": "string"}, "rediscover_hours": {"type": "string"},
    },
}
CHECKS = [
    {"id": "credentials", "label": "Tenant, application and credential look right"},
    {"id": "token", "label": "Microsoft Entra issues a token for the application"},
    {"id": "sites", "label": "The chosen sites can be read"},
    {"id": "permissions", "label": "File permissions can be read"},
    {"id": "site_groups", "label": "SharePoint groups can be expanded"},
    {"id": "org_domains", "label": "Organization-wide sharing maps to your domains"},
]
APP_STEPS = [
    {"text": "In the Microsoft Entra admin center, App registrations, New registration: name it agentsearch, "
             "single tenant, no redirect URI.", "url": APP_REG_URL},
    {"text": "API permissions, Add a permission, Microsoft Graph, Application permissions: Sites.Read.All, "
             "Files.Read.All, GroupMember.Read.All, User.Read.All (or Sites.Selected instead of Sites.Read.All and "
             "Files.Read.All, see the admin guide)."},
    {"text": "Add a permission, SharePoint, Application permissions: Sites.Read.All (for SharePoint groups)."},
    {"text": "Grant admin consent for your organization (a Global or Privileged Role Administrator)."},
    {"text": "Overview page: copy the Directory (tenant) ID and the Application (client) ID into this form."},
]
MANIFEST = {
    "kind": "sharepoint", "title": "SharePoint and OneDrive",
    "summary": "Documents in SharePoint Online sites and OneDrive for Business, with their permissions, sharing "
               "links and SharePoint groups.",
    "methods": [
        {"id": "certificate", "label": "App registration with a certificate", "recommended": True,
         "scopes": GRAPH_APP_PERMISSIONS,
         "description": "An Entra application reads the sites you choose with application permissions. A "
                        "certificate also lets it expand SharePoint groups (SharePoint accepts only "
                        "certificate-based app tokens).",
         "coverage": "The sites you choose (or all), optionally every OneDrive, with permissions",
         "fields": [
             {"key": "tenant_id", "label": "Directory (tenant) ID", "type": "text", "required": True,
              "placeholder": "00000000-0000-0000-0000-000000000000",
              "how_to_get": {"summary": "Shown on the app registration's Overview page.", "steps": APP_STEPS,
                             "docs_url": "https://learn.microsoft.com/en-us/entra/identity-platform/"
                                         "quickstart-register-app"}},
             {"key": "client_id", "label": "Application (client) ID", "type": "text", "required": True,
              "placeholder": "00000000-0000-0000-0000-000000000000",
              "how_to_get": {"summary": "Shown on the app registration's Overview page.", "steps": APP_STEPS}},
             {"key": "certificate_pem", "label": "Certificate and private key (PEM)", "type": "file",
              "required": True, "accept": ".pem,.crt,.key,text/plain",
              "help": "One PEM file holding the private key and the certificate. Upload only the certificate "
                      "(.cer) to Entra.",
              "how_to_get": {"summary": "Create a key pair, upload the public certificate to the app "
                                        "registration, keep the PEM with the private key for this form.",
                             "steps": [
                                 {"text": "Create a self-signed certificate valid for up to 2 years, e.g. "
                                          "openssl req -x509 -newkey rsa:3072 -nodes -days 730 -subj "
                                          "\"/CN=agentsearch\" -keyout key.pem -out cert.pem, then "
                                          "cat key.pem cert.pem > agentsearch.pem."},
                                 {"text": "App registration, Certificates & secrets, Certificates, Upload "
                                          "certificate: choose cert.pem.", "url": APP_REG_URL},
                                 {"text": "Choose agentsearch.pem here. It is stored encrypted."}],
                             "docs_url": "https://learn.microsoft.com/en-us/entra/identity-platform/"
                                         "howto-create-self-signed-certificate"}},
             {"key": "sites", "label": "Sites", "type": "text", "required": False,
              "placeholder": "all, or https://contoso.sharepoint.com/sites/finance, ...",
              "help": "all (needs Sites.Read.All) or a comma-separated list of site URLs (works with "
                      "Sites.Selected)."},
             {"key": "include_onedrive", "label": "Include every user's OneDrive", "type": "text",
              "required": False, "placeholder": "false"},
             {"key": "org_domains", "label": "Organization domains", "type": "text", "required": False,
              "placeholder": "contoso.com",
              "help": "Who 'People in your organization' links and Everyone groups stand for. Empty: read from "
                      "the tenant's verified domains (needs Organization.Read.All), else such links grant "
                      "nothing."},
         ],
         "checks": CHECKS},
        {"id": "secret", "label": "App registration with a client secret", "recommended": False,
         "scopes": GRAPH_APP_PERMISSIONS,
         "description": "Same application permissions with a client secret. SharePoint groups cannot be expanded "
                        "with a secret, so files shared only through a SharePoint group stay hidden.",
         "coverage": "The sites you choose, without SharePoint group membership",
         "fields": [
             {"key": "tenant_id", "label": "Directory (tenant) ID", "type": "text", "required": True,
              "how_to_get": {"summary": "Shown on the app registration's Overview page.", "steps": APP_STEPS}},
             {"key": "client_id", "label": "Application (client) ID", "type": "text", "required": True,
              "how_to_get": {"summary": "Shown on the app registration's Overview page.", "steps": APP_STEPS}},
             {"key": "client_secret", "label": "Client secret value", "type": "secret", "required": True,
              "how_to_get": {"summary": "Create a client secret on the app registration.",
                             "steps": [{"text": "App registration, Certificates & secrets, Client secrets, New "
                                                "client secret; copy the Value (not the Secret ID) right away.",
                                        "url": APP_REG_URL}],
                             "docs_url": "https://learn.microsoft.com/en-us/entra/identity-platform/"
                                         "how-to-add-credentials"}},
             {"key": "sites", "label": "Sites", "type": "text", "required": False,
              "placeholder": "all, or https://contoso.sharepoint.com/sites/finance, ..."},
             {"key": "org_domains", "label": "Organization domains", "type": "text", "required": False,
              "placeholder": "contoso.com"},
         ],
         "checks": CHECKS},
    ],
    "checks": CHECKS,
}


# ------------------------------------------------------------------------------------------------ helpers
def split_list(v) -> list[str]:
    if v is None:
        return []
    items = v if isinstance(v, list) else str(v).replace(";", ",").replace("\n", ",").split(",")
    return [x.strip() for x in items if x and str(x).strip()]


def truthy(v) -> bool:
    return str(v or "").strip().lower() in ("1", "true", "yes", "on")


def content_key(f: dict) -> str:
    parts = [f.get("cTag") or f.get("eTag") or "", str(f.get("size") or 0), f.get("name") or "",
             ((f.get("file") or {}).get("hashes") or {}).get("quickXorHash") or ""]
    return hashlib.sha256("\x00".join(parts).encode()).hexdigest()[:16]


def make_rev(content: str, acl: str) -> str:
    return f"{REV}.{content}.{acl}"


def parse_rev(rev: str | None) -> tuple[str, str] | None:
    if not rev or not rev.startswith(REV + "."):
        return None
    _, content, acl = rev.split(".", 2)
    return content, acl


def site_collection(site_id: str) -> str:
    parts = site_id.split(",")
    return parts[1] if len(parts) >= 2 else hashlib.sha256(site_id.encode()).hexdigest()[:32]


def _skip(sid: str, f: dict, mime: str, reason: str, detail: str, rev: str | None) -> dict:
    print(f"skip {sid} {reason}: {detail}", file=sys.stderr)
    return {"type": "skip", "source_id": sid, "title": f.get("name", ""), "uri": f.get("webUrl"),
            "content_type": mime, "reason": reason, "detail": detail[:200], "revision": rev}


def org_domains(g: Graph, config: dict, cp: dict) -> list[str]:
    configured = [d.lower() for d in split_list(config.get("org_domains"))]
    if configured:
        return configured
    if cp.get("org_domains") is not None:
        return list(cp["org_domains"])
    try:
        body = g.get_json("organization?$select=verifiedDomains")
        doms = sorted({d["name"].lower() for o in body.get("value") or [] for d in o.get("verifiedDomains") or []
                       if d.get("name") and not d["name"].lower().endswith(".onmicrosoft.com")})
    except GraphError as e:
        if e.status in (401, 403):
            doms = []
        else:
            raise
    cp["org_domains"] = doms
    return doms


def discover(g: Graph, config: dict) -> dict[str, dict]:
    """drive id -> {site_id, site_url, name}."""
    drives: dict[str, dict] = {}
    wanted = split_list(config.get("sites")) or ["all"]
    sites: list[dict] = []
    if any(w.lower() == "all" for w in wanted):
        sites = [{"id": s["id"], "webUrl": s.get("webUrl")} for s in
                 g.pages("sites/getAllSites?$select=id,webUrl,displayName&$top=999")]
    for w in wanted:
        if w.lower() == "all":
            continue
        u = urlparse(w if "://" in w else f"https://{w}")
        s = g.get_json(f"sites/{u.netloc}:{quote(u.path.rstrip('/') or '/')}")
        sites.append({"id": s["id"], "webUrl": s.get("webUrl") or w})
    for s in sites:
        for d in g.pages(f"sites/{s['id']}/drives?$select=id,name,webUrl,driveType"):
            drives[d["id"]] = {"site_id": s["id"], "site_url": (s.get("webUrl") or "").rstrip("/"),
                               "name": d.get("name", "")}
    if truthy(config.get("include_onedrive")):
        for u in g.pages("users?$select=id,userPrincipalName&$top=999"):
            try:
                d = g.get_json(f"users/{u['id']}/drive?$select=id,name,webUrl")
            except GraphError as e:
                if e.status in (403, 404):  # no OneDrive provisioned / no licence
                    continue
                raise
            web = (d.get("webUrl") or "").rstrip("/")
            drives[d["id"]] = {"site_id": f"onedrive:{u['id']}", "site_url": web.rsplit("/", 1)[0] if web else "",
                               "name": d.get("name", "OneDrive")}
    return drives


class Run:
    """One read call: Graph client, mapping context per site, principal records emitted once."""

    def __init__(self, g: Graph, config: dict, cp: dict, known: dict, stats: dict, max_records: int):
        self.g, self.config, self.cp, self.stats = g, config, cp, stats
        self.known = dict(known)  # updated as records are emitted, so a file is not fetched twice in one call
        self.max_records = max_records
        self.ctx_by_site: dict[str, pm.Ctx] = {}
        self.org = org_domains(g, config, cp)
        self.can_expand = bool(config.get("certificate_pem"))
        self.emitted_users: set[str] = set()
        self.site_groups: dict[str, list[str]] = {k: list(v) for k, v in (cp.get("site_groups") or {}).items()}
        # site-group expansions of this round, kept in the checkpoint so the read calls of one round do not
        # re-read them over SharePoint REST (the round's first call refreshes them; huge groups are not kept)
        self.sg_cache: dict[str, dict[str, dict]] = cp.setdefault("sg_cache", {})

    def chunk(self) -> int:
        """Files per permission batch: never more than the downloads still allowed in this call."""
        return max(1, min(PERM_BATCH, self.max_records - self.stats["fetched"]))

    def full(self) -> bool:
        return self.stats["fetched"] >= self.max_records or self.stats["listed"] >= LIST_CAP

    def ctx(self, site_id: str) -> pm.Ctx:
        if site_id not in self.ctx_by_site:
            self.ctx_by_site[site_id] = pm.Ctx(org_domains=self.org, site_collection=site_collection(site_id),
                                               anonymous_links=str(self.config.get("anonymous_links") or "exclude"))
            for gid, v in (self.sg_cache.get(site_id) or {}).items():
                self.ctx_by_site[site_id].site_groups[gid] = pm.SiteGroup(id=gid, **v)
        return self.ctx_by_site[site_id]

    def site_url(self, site_id: str) -> str:
        for d in (self.cp.get("drives") or {}).values():
            if d["site_id"] == site_id:
                return d["site_url"]
        return ""

    def expand(self, site_id: str, gids: set[str]) -> Iterator[dict]:
        """Expand (once per call) the SharePoint groups of a site; emits principal records."""
        ctx = self.ctx(site_id)
        for gid in sorted(gids - set(ctx.site_groups)):
            key = pm.sp_group_key(ctx.site_collection, gid)
            if not self.can_expand or site_id.startswith("onedrive:"):
                ctx.site_groups[gid] = pm.SiteGroup(id=gid)
                continue
            try:
                body = self.g.sp_rest(self.site_url(site_id), f"web/sitegroups/getbyid({gid})/users")
            except GraphError as e:
                if e.status == 404:  # the group was deleted: report it with no members
                    ctx.site_groups[gid] = pm.SiteGroup(id=gid)
                    yield {"type": "principal", "kind": "group", "key": key, "members": []}
                    continue
                raise
            sg = pm.site_group_from_rest(gid, "", body.get("value") or [], ctx)
            ctx.site_groups[gid] = sg
            if len(sg.members) <= SG_CACHE_MAX:
                self.sg_cache.setdefault(site_id, {})[gid] = {"title": sg.title, "members": sg.members,
                                                              "everyone": sg.everyone, "aliases": sg.aliases}
            self.site_groups.setdefault(site_id, [])
            if gid not in self.site_groups[site_id]:
                self.site_groups[site_id].append(gid)
            for k in sg.members:
                if k in sg.aliases and k not in self.emitted_users:
                    self.emitted_users.add(k)
                    yield {"type": "principal", "kind": "user", "key": k, "alias_keys": sg.aliases[k]}
            self.stats["principals"] += 1
            yield {"type": "principal", "kind": "group", "key": key, "display_name": sg.title or None,
                   "members": sg.members, "everyone": sg.everyone}

    def refresh_groups(self) -> Iterator[dict]:
        for site_id, gids in sorted(self.site_groups.items()):
            if site_id in {d["site_id"] for d in (self.cp.get("drives") or {}).values()}:
                yield from self.expand(site_id, set(gids))

    def files(self, did: str, items: list[dict]) -> Iterator[dict]:
        """Change detection, permissions (batched), download, for files listed by delta or children."""
        info = (self.cp.get("drives") or {}).get(did) or {"site_id": "", "site_url": ""}
        ctx = self.ctx(info["site_id"])
        todo: list[tuple[dict, str, str, str | None]] = []
        for f in items:
            self.stats["listed"] += 1
            sid = f"{did}:{f['id']}"
            mime = textof.mime_for(f.get("name", ""), (f.get("file") or {}).get("mimeType"))
            c = content_key(f)
            try:
                kind = textof.precheck(f.get("name", ""), mime, int(f.get("size") or 0))
            except extract.Skip as s:
                rev = make_rev(c, "-")
                if self.known.get(sid) == rev:
                    self.stats["unchanged"] += 1
                    yield {"type": "unchanged", "source_id": sid, "revision": rev}
                else:
                    self.stats["fetched"] += 1
                    self.known[sid] = rev
                    yield _skip(sid, f, mime, s.reason, s.detail, rev)
                continue
            todo.append((f, sid, mime, kind))
        res = self.g.batch([(str(i), f"/drives/{did}/items/{f['id']}/permissions") for i, (f, *_r) in
                            enumerate(todo)]) if todo else {}
        self.stats["permission_reads"] += len(todo)
        for i, (f, sid, mime, kind) in enumerate(todo):
            status, body = res.get(str(i), (0, None))
            if status == 404:  # deleted between listing and now
                if sid in self.known:
                    yield {"type": "delete", "source_id": sid}
                continue
            if status != 200:
                raise GraphError(status, "permissions", f"permissions of {sid}: {json.dumps(body)[:200]}")
            m = pm.map_permissions((body or {}).get("value") or [], ctx)
            if m.site_groups:
                yield from self.expand(info["site_id"], m.site_groups)
                m = pm.map_permissions((body or {}).get("value") or [], ctx)  # with the everyone bits known
            for key, oid in m.links.items():
                if key not in self.emitted_users:
                    self.emitted_users.add(key)
                    yield {"type": "principal", "kind": "user", "key": key,
                           "link": {"source": "entra", "external_id": oid}}
            if "anonymous_link" in m.flags:
                self.stats["anonymous_links"] += 1
            c = content_key(f)
            rev = make_rev(c, m.digest())
            prev = parse_rev(self.known.get(sid))
            allow = sorted(m.allow)
            if prev and prev[0] == c:
                if prev[1] == m.digest():
                    self.stats["unchanged"] += 1
                    yield {"type": "unchanged", "source_id": sid, "revision": rev}
                else:
                    self.stats["acl_updates"] += 1
                    self.known[sid] = rev
                    yield {"type": "acl", "source_id": sid, "acl": allow, "acl_deny": [], "revision": rev}
                continue
            self.stats["fetched"] += 1
            self.known[sid] = rev
            try:
                data = self.g.download(f"drives/{did}/items/{f['id']}/content", extract.MAX_BYTES)
                text, title = textof.text_of(f.get("name", ""), mime, data, kind)
            except extract.Skip as s:
                yield _skip(sid, f, mime, s.reason, s.detail, rev)
                continue
            except Throttled:
                raise
            except GraphError as e:
                if e.status in (403, 404, 423):  # blocked, gone, locked: skip this file, retried next change
                    yield _skip(sid, f, mime, "fetch_failed", f"HTTP {e.status} {e.code}", None)
                    continue
                raise
            doc: dict[str, Any] = {"source_id": sid, "title": title, "uri": f.get("webUrl"), "text": text,
                                   "source_updated_at": f.get("lastModifiedDateTime"), "acl": allow,
                                   "content_type": mime, "revision": rev}
            if m.flags:
                doc["flags"] = sorted(m.flags)
            yield {"type": "record", "doc": doc}


def _delta_start(did: str) -> str:
    return f"drives/{did}/root/delta?$select={SELECT}&$top=200"


def _page_through(run: Run, did: str, cur: dict, on_folder) -> Iterator[dict]:
    """Process delta pages of one drive from `cur` ({delta, page, offset}) until the drive is caught up or the
    call is full. Sets cur["done"]."""
    url = cur.get("page") or cur.get("delta") or _delta_start(did)
    offset = int(cur.get("offset") or 0)
    while True:
        body = run.g.get_json(url, headers={"Prefer": DELTA_PREFER})
        run.stats["delta_pages"] += 1
        items = body.get("value") or []
        i = offset
        while i < len(items):
            chunk = []
            size = run.chunk()
            while i < len(items) and len(chunk) < size:
                f = items[i]
                i += 1
                sid = f"{did}:{f['id']}"
                if f.get("deleted"):
                    if sid in run.known:
                        run.stats["deleted"] += 1
                        yield {"type": "delete", "source_id": sid}
                    else:
                        on_folder(did, f, deleted=True)
                elif f.get("folder") is not None or f.get("root") is not None:
                    on_folder(did, f, deleted=False)
                elif f.get("file") is not None:
                    chunk.append(f)
            yield from run.files(did, chunk)
            if run.full() and i < len(items):
                cur.update(page=url, offset=i, done=False)
                return
        nxt = body.get("@odata.nextLink")
        if nxt:
            url, offset = nxt, 0
            if run.full():
                cur.update(page=url, offset=0, done=False)
                return
            continue
        cur.update(delta=body.get("@odata.deltaLink") or cur.get("delta"), page=None, offset=0, done=True)
        return


def _sweep(run: Run, did: str) -> Iterator[dict]:
    """Presence sweep: list every file id of the drive (fresh delta, ids only) and delete known files of this
    drive that no longer exist. Runs to completion within one call."""
    present: set[str] = set()
    url = f"drives/{did}/root/delta?$select=id,file,deleted&$top=999"
    while url:
        body = run.g.get_json(url)
        for f in body.get("value") or []:
            if f.get("file") is not None and not f.get("deleted"):
                present.add(f"{did}:{f['id']}")
        url = body.get("@odata.nextLink")
    for sid in sorted(k for k in run.known if k.startswith(did + ":") and k not in present):
        run.stats["deleted"] += 1
        yield {"type": "delete", "source_id": sid}


def _subtree(run: Run, task: list) -> Iterator[dict]:
    """Re-read permissions below a folder whose sharing changed: [drive, folder id, page url | None, offset,
    pending folder ids]. Returns with task updated when the call is full."""
    did = task[0]
    while True:
        url = task[2] or f"drives/{did}/items/{task[1]}/children?$select={SELECT}&$top=200"
        body = run.g.get_json(url)
        items = body.get("value") or []
        files = []
        for f in items[int(task[3] or 0):]:
            if f.get("folder") is not None:
                task[4].append(f["id"])
            elif f.get("file") is not None:
                files.append(f)
        i = 0
        while i < len(files):
            n = run.chunk()
            yield from run.files(did, files[i:i + n])
            i += n
        nxt = body.get("@odata.nextLink")
        if nxt:
            task[2], task[3] = nxt, 0
        elif task[4]:
            task[1], task[2], task[3] = task[4].pop(), None, 0
        else:
            task[1] = None
            return
        if run.full():
            return


# ------------------------------------------------------------------------------------------------ ops
def spec(_: dict) -> Iterator[dict]:
    yield {"type": "spec", "config_schema": CONFIG_SCHEMA, "manifest": MANIFEST}


def read(payload: dict) -> Iterator[dict]:
    """Checkpoint: {drives: {id: {site_id, site_url, name}}, discovered_at, cursors: {drive: {delta, page,
    offset}}, queue: [drive], subtrees: [[drive, folder, page, offset, pending]], sweeps: [drive], round_full,
    last_full, org_domains, site_groups: {site: [group id]}}."""
    config = payload["config"]
    cp: dict = json.loads(json.dumps(payload.get("checkpoint") or {}))
    known: dict[str, str] = payload.get("known") or {}
    max_records = int(payload.get("max_records") or 200)
    stats = {k: 0 for k in ("listed", "fetched", "unchanged", "downloaded", "acl_updates", "deleted",
                            "permission_reads", "delta_pages", "principals", "anonymous_links", "graph_calls",
                            "batch_calls", "throttled", "throttle_wait_ms", "sp_rest_calls")}
    g = Graph(config, stats=stats)
    now = datetime.now(UTC)
    try:
        new_round = not (cp.get("queue") or cp.get("subtrees") or cp.get("sweeps"))
        if new_round:
            cp.pop("org_domains", None)  # re-read once per round
            cp.pop("sg_cache", None)  # site groups too
        run = Run(g, config, cp, known, stats, max_records)
        if new_round:
            hours = float(config.get("rediscover_hours") or 6)
            if not cp.get("drives") or not cp.get("discovered_at") or \
                    now - datetime.fromisoformat(cp["discovered_at"]) >= timedelta(hours=hours):
                old = set(cp.get("drives") or {})
                cp["drives"] = discover(g, config)
                cp["discovered_at"] = now.isoformat()
                for gone in sorted(old - set(cp["drives"])):  # a library removed or taken out of scope
                    for sid in sorted(k for k in known if k.startswith(gone + ":")):
                        stats["deleted"] += 1
                        yield {"type": "delete", "source_id": sid}
                    (cp.get("cursors") or {}).pop(gone, None)
            full_h = float(config.get("full_reconcile_hours") or 168)
            full = not cp.get("last_full") or now - datetime.fromisoformat(cp["last_full"]) >= timedelta(hours=full_h)
            cursors = cp.setdefault("cursors", {})
            if full:
                for did in cp["drives"]:
                    cursors[did] = {"delta": None, "page": None, "offset": 0}
                cp["sweeps"] = sorted(d for d in cp["drives"] if any(k.startswith(d + ":") for k in known))
            cp["round_full"] = full
            cp["queue"] = sorted(cp["drives"])
            yield from run.refresh_groups()

        subtrees: list = cp.setdefault("subtrees", [])
        sweeps: list = cp.setdefault("sweeps", [])

        def on_folder(did: str, f: dict, deleted: bool) -> None:
            if deleted:
                if did not in sweeps:
                    sweeps.append(did)
            elif f.get("@microsoft.graph.sharedChanged") and not cp.get("round_full"):
                subtrees.append([did, f["id"], None, 0, []])

        while cp["queue"] and not run.full():
            did = cp["queue"][0]
            cur = cp.setdefault("cursors", {}).setdefault(did, {"delta": None, "page": None, "offset": 0})
            try:
                yield from _page_through(run, did, cur, on_folder)
            except GraphError as e:
                if e.status == 410 or e.code in ("resyncRequired", "resyncChangesApplyDifferences"):
                    cur.update(delta=None, page=None, offset=0, done=False)  # token expired: enumerate again
                    if did not in sweeps:
                        sweeps.append(did)
                    continue
                if e.status == 404 and not cur.get("page"):  # library deleted since discovery
                    cp["queue"].pop(0)
                    continue
                raise
            if cur.pop("done", False):
                cp["queue"].pop(0)
        while subtrees and not run.full() and not cp["queue"]:
            yield from _subtree(run, subtrees[0])
            if subtrees[0][1] is None:
                subtrees.pop(0)
        while sweeps and not run.full() and not cp["queue"] and not subtrees:
            yield from _sweep(run, sweeps.pop(0))
        done = not (cp["queue"] or subtrees or sweeps)
        if done and cp.get("round_full"):
            cp["last_full"] = now.isoformat()
        cp["site_groups"] = run.site_groups
    finally:
        g.close()
    yield {"type": "checkpoint", "done": done, "stats": stats, "checkpoint": cp}


# ------------------------------------------------------------------------------------------------ diagnose
class _Fail(Exception):
    def __init__(self, message: str, fix: dict | None = None, status: str = "fail"):
        super().__init__(message)
        self.message, self.fix, self.status = message, fix, status


CONSENT_FIX = {"label": "Open API permissions", "url": f"{ENTRA}/#view/Microsoft_AAD_RegisteredApps/"
                                                         "ApplicationsListBlade"}


def _token_fail(e: AuthError, config: dict) -> _Fail:
    d = e.message
    if "AADSTS7000215" in d or "AADSTS7000222" in d:
        return _Fail("The client secret is wrong or expired; create a new one", CONSENT_FIX)
    if "AADSTS700016" in d:
        return _Fail(f"No application {config.get('client_id')} in tenant {config.get('tenant_id')}", CONSENT_FIX)
    if "AADSTS90002" in d or "AADSTS900023" in d:
        return _Fail(f"Tenant {config.get('tenant_id')} not found")
    if "AADSTS700027" in d or "AADSTS700024" in d:
        return _Fail("The certificate is not registered on the application (upload cert.pem under Certificates "
                     "& secrets)", CONSENT_FIX)
    return _Fail(f"Microsoft Entra refused the token request: {e.code}: {d[:200]}")


def diagnose(payload: dict) -> Iterator[dict]:
    config = payload.get("config") or {}
    state: dict[str, Any] = {}
    stopped = False
    for chk in CHECKS:
        rec = {"type": "diagnostic", "id": chk["id"], "label": chk["label"]}
        if stopped:
            yield {**rec, "status": "skipped", "message": ""}
            continue
        try:
            ok, msg = _run_check(chk["id"], config, state)
            yield {**rec, "status": "ok" if ok else "skipped", "message": msg}
        except _Fail as f:
            stopped = True
            yield {**rec, "status": f.status, "message": f.message, **({"fix": f.fix} if f.fix else {})}
        except Throttled:
            stopped = True
            yield {**rec, "status": "fail", "message": "Microsoft Graph is throttling the application; try again "
                                                        "in a few minutes"}
        except Exception as e:
            stopped = True
            yield {**rec, "status": "fail", "message": f"{type(e).__name__}: {e}"[:300]}
    if "g" in state:
        state["g"].close()


def _run_check(cid: str, config: dict, state: dict) -> tuple[bool, str]:
    if cid == "credentials":
        for k, label in (("tenant_id", "Directory (tenant) ID"), ("client_id", "Application (client) ID")):
            if not str(config.get(k) or "").strip():
                raise _Fail(f"Enter the {label}")
        if not config.get("certificate_pem") and not config.get("client_secret"):
            raise _Fail("Add the certificate (PEM) or a client secret")
        try:
            g = state["g"] = Graph(config, stats={})
        except ValueError as e:
            raise _Fail(f"The certificate file cannot be used: {e}") from None
        how = f"certificate {g.cert['thumbprint'].upper()}" if g.cert else "client secret"
        return True, f"Application {config['client_id']} with a {how}"
    g: Graph = state["g"]
    if cid == "token":
        try:
            g.token()
        except AuthError as e:
            raise _token_fail(e, config) from None
        return True, "Token issued"
    if cid == "sites":
        try:
            drives = discover(g, {**config, "include_onedrive": False})
        except GraphError as e:
            if e.status in (401, 403):
                wanted = split_list(config.get("sites")) or ["all"]
                if any(w.lower() == "all" for w in wanted):
                    raise _Fail("Listing all sites needs the Sites.Read.All application permission with admin "
                                "consent. With Sites.Selected, list the sites instead.", CONSENT_FIX) from None
                raise _Fail("A site refused the application: grant it Sites.Read.All, or with Sites.Selected "
                            "grant this application read access to each listed site", CONSENT_FIX) from None
            if e.status == 404:
                raise _Fail(f"Site not found: {e.message}") from None
            raise
        state["drives"] = drives
        if not drives:
            raise _Fail("No document libraries found in the chosen sites")
        return True, f"{len(drives)} document libraries"
    if cid == "permissions":
        did = sorted(state["drives"])[0]
        try:
            g.get_json(f"drives/{did}/root/permissions")
        except GraphError as e:
            if e.status in (401, 403):
                raise _Fail("Permissions cannot be read: the application needs Files.Read.All or Sites.Read.All "
                            "(or Sites.Selected read on the site)", CONSENT_FIX) from None
            raise
        return True, "Permissions readable"
    if cid == "site_groups":
        if not config.get("certificate_pem"):
            return False, ("With a client secret, SharePoint groups cannot be expanded: files shared only through "
                           "a SharePoint group (e.g. a site's Members group) stay hidden. Use a certificate.")
        d = state["drives"][sorted(state["drives"])[0]]
        try:
            g.sp_rest(d["site_url"], "web/sitegroups?$select=Id,Title&$top=1")
        except AuthError as e:
            raise _token_fail(e, config) from None
        except GraphError as e:
            if e.status in (401, 403):
                raise _Fail("SharePoint refused the application: add the SharePoint application permission "
                            "Sites.Read.All (or Sites.Selected) with admin consent", CONSENT_FIX) from None
            raise
        return True, "SharePoint groups readable"
    if cid == "org_domains":
        doms = org_domains(g, config, {})
        if not doms:
            return False, ("Organization-wide links and Everyone groups grant nothing: name your domains, or grant "
                           "Organization.Read.All so they are read from the tenant.")
        return True, f"Organization means {', '.join(doms)}"
    raise _Fail(f"unknown check {cid}")


def check(payload: dict) -> Iterator[dict]:
    diags = list(diagnose(payload))
    bad = next((d for d in diags if d["status"] not in ("ok", "skipped")), None)
    yield {"type": "check", "ok": bad is None, "message": bad["message"] if bad else ""}


def verify(payload: dict) -> Iterator[dict]:
    """Live re-check of one file for one user (app-only cannot act as the user): the item must exist, and its
    current permissions must grant the user directly, through an Entra group (checkMemberGroups, transitive) or
    the organization (member, not guest). A grant only through a SharePoint group -> unsupported (Postgres keeps
    deciding)."""
    config = payload["config"]
    did, _, iid = payload["source_id"].partition(":")
    email = (payload.get("user_email") or "").strip().lower()
    g = Graph(config, stats={})
    try:
        try:
            f = g.get_json(f"drives/{did}/items/{iid}?$select=id,cTag,size,name,deleted")
            perms = g.get_json(f"drives/{did}/items/{iid}/permissions").get("value") or []
        except GraphError as e:
            if e.status == 404:
                yield {"type": "verify", "outcome": "missing", "content_hash": None}
                return
            raise
        h = hashlib.sha256(content_key(f).encode()).hexdigest()
        exp = payload.get("content_hash")
        ok_outcome = "changed" if exp and exp != h else "ok"
        m = pm.map_permissions(perms, pm.Ctx(org_domains=org_domains(g, config, {})))
        if f"user:{email}" in m.allow:
            yield {"type": "verify", "outcome": ok_outcome, "content_hash": h}
            return
        try:
            u = g.get_json(f"users/{quote(email)}?$select=id,userType")
        except GraphError as e:
            if e.status == 404:
                yield {"type": "verify", "outcome": "denied", "content_hash": h}
                return
            raise
        dom = email.rsplit("@", 1)[-1]
        if u.get("userType", "Member") == "Member" and f"domain:{dom}" in m.allow:
            yield {"type": "verify", "outcome": ok_outcome, "content_hash": h}
            return
        if f"user:entra:{u['id'].lower()}" in m.allow:
            yield {"type": "verify", "outcome": ok_outcome, "content_hash": h}
            return
        gids = [k.split(":", 2)[2] for k in m.allow if k.startswith("group:entra:") and k.count(":") == 2]
        if gids:
            r = g.request("POST", f"users/{u['id']}/checkMemberGroups", json={"groupIds": gids[:20]})
            if r.status_code == 200 and (r.json().get("value") or []):
                yield {"type": "verify", "outcome": ok_outcome, "content_hash": h}
                return
        outcome = "unsupported" if m.site_groups else "denied"
        yield {"type": "verify", "outcome": outcome, "content_hash": h}
    finally:
        g.close()


HANDLERS = {"spec": spec, "check": check, "diagnose": diagnose, "read": read, "verify": verify}
