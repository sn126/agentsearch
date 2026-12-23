"""Fake Microsoft identity platform + Microsoft Graph + SharePoint REST, for tests and the synthetic sync
benchmark. No live tenant exists for this product yet: the response shapes follow the Graph v1.0 reference
(driveItem, permission with grantedToV2 / grantedToIdentitiesV2 / link, delta with @odata.nextLink /
@odata.deltaLink, JSON batching, Retry-After throttling) and SharePoint REST (sitegroups/users, odata=nometadata).

  python -m agentsearch_connectors.sharepoint.fake_graph --fixture tenant.json [--port 0]
  python -m agentsearch_connectors.sharepoint.fake_graph --synthetic 100000 [--port 0]
prints `PORT <n>` and serves until killed. Base URLs: Graph http://127.0.0.1:<n>/v1.0, login http://127.0.0.1:<n>,
SharePoint REST http://127.0.0.1:<n>/sp.

Model:
- items have explicit permissions and `inherit` (default true); an item's effective permissions are its own plus
  its parent's effective ones (marked inheritedFrom) unless inheritance is broken, as SharePoint computes them.
- every change bumps a global sequence; a delta token is a sequence number; delta returns the latest state of
  every item changed after it (deleted items as {"deleted": {}}). A permission change bumps only the item whose
  permissions changed (descendants that inherit do not appear in delta, as in SharePoint) and marks it
  `@microsoft.graph.sharedChanged` when the request has `Prefer: deltashowsharingchanges`. Deleting a folder
  returns only the folder as deleted.
- tokens: client_credentials with client_secret or a certificate client_assertion (RS256, x5t checked against the
  registered certificate). SharePoint REST refuses secret-issued tokens ("Unsupported app only token"), as
  SharePoint Online does.
- `throttle_every`: every Nth Graph request answers 429 with Retry-After (also inside $batch).

Admin endpoints (tests): POST /_admin/mutate {"ops": [...]}, GET /_admin/stats, GET /_admin/truth?user=<oid>,
GET /_admin/items.
"""
from __future__ import annotations

import argparse
import base64
import copy
import hashlib
import json
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlencode, urlparse

PAGE = 200  # delta / children page size
EVERYONE_EXCEPT_EXTERNAL = "c:0-.f|rolemanager|spo-grid-all-users/"
EVERYONE = "c:0(.s|true"


def _b64d(s: str) -> bytes:
    s = s.replace("+", "-").replace("/", "_").rstrip("=")
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class Tenant:
    def __init__(self, data: dict):
        self.lock = threading.RLock()
        self.tenant_id = data.get("tenant_id", "11111111-2222-3333-4444-555555555555")
        self.client_id = data.get("client_id", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
        self.client_secret = data.get("client_secret", "fake-secret")
        self.cert_thumbprint = (data.get("certificate_thumbprint") or "").lower()
        self.cert_thumbprint_sha256 = ""
        self.cert_pem = data.get("certificate_pem_public")
        self.org_domains = data.get("org_domains", ["contoso.example"])
        self.organization_forbidden = bool(data.get("organization_forbidden"))
        self.throttle_every = int(data.get("throttle_every") or 0)
        self.users = {u["id"]: u for u in data.get("users", [])}
        self.groups = {g["id"]: g for g in data.get("groups", [])}
        self.seq = 0
        self.items: dict[str, dict] = {}  # f"{drive}:{item}" -> item
        self.children: dict[str, list[str]] = {}
        self.drives: dict[str, dict] = {}
        self.sites: dict[str, dict] = {}
        self.counts: dict[str, int] = {}
        self.requests = 0
        for s in data.get("sites", []):
            self._add_site(s)
        for od in data.get("onedrive", []):
            self._add_drive(od["drive"], site=None, owner=od["user"])

    # ------------------------------------------------------------------ building
    def _add_site(self, s: dict) -> None:
        site = {"id": s["id"], "url": s["url"], "name": s.get("name", s["url"].rsplit("/", 1)[-1]),
                "groups": s.get("groups", {}), "drives": []}
        self.sites[s["id"]] = site
        for d in s.get("drives", []):
            self._add_drive(d, site=site)

    def _add_drive(self, d: dict, site: dict | None, owner: str | None = None) -> None:
        did = d["id"]
        drive = {"id": did, "name": d.get("name", "Documents"), "site": site["id"] if site else None,
                 "owner": owner, "root": None, "driveType": "documentLibrary" if site else "business"}
        self.drives[did] = drive
        if site:
            site["drives"].append(did)
        root = d.get("root") or {"name": "root", "children": []}
        rid = self._add_item(did, root, None)
        drive["root"] = rid

    def _add_item(self, did: str, node: dict, parent: str | None) -> str:
        self.seq += 1
        name = node.get("name", "")
        iid = node.get("id") or "01" + hashlib.sha1(f"{did}/{parent}/{name}".encode()).hexdigest()[:30].upper()
        is_folder = "children" in node
        it = {"id": iid, "drive": did, "parent": parent, "name": node.get("name", iid),
              "folder": is_folder, "text": node.get("text", ""), "mime": node.get("mime", "text/plain"),
              "perms": [self._perm(p) for p in node.get("perms", [])], "inherit": node.get("inherit", True),
              "seq": self.seq, "perm_seq": 0, "ctag": 1, "deleted": False, "created": "2026-01-01T00:00:00Z",
              "modified": node.get("modified", "2026-01-02T00:00:00Z")}
        self.items[f"{did}:{iid}"] = it
        self.children.setdefault(f"{did}:{iid}", [])
        if parent is not None:
            self.children[f"{did}:{parent}"].append(iid)
        for c in node.get("children", []) if is_folder else []:
            self._add_item(did, c, iid)
        return iid

    @staticmethod
    def _perm(p: dict) -> dict:
        p = copy.deepcopy(p)
        p.setdefault("id", hashlib.sha1(json.dumps(p, sort_keys=True).encode()).hexdigest()[:20])
        p.setdefault("roles", ["read"])
        return p

    # ------------------------------------------------------------------ views
    def item(self, did: str, iid: str) -> dict | None:
        return self.items.get(f"{did}:{iid}")

    def effective(self, it: dict) -> list[dict]:
        own = [copy.deepcopy(p) for p in it["perms"]]
        if not it["inherit"] or it["parent"] is None:
            return own
        parent = self.items[f"{it['drive']}:{it['parent']}"]
        inherited = []
        for p in self.effective(parent):
            q = copy.deepcopy(p)
            q.setdefault("inheritedFrom", {"driveId": it["drive"], "id": parent["id"]})
            inherited.append(q)
        return own + inherited

    def site_of(self, did: str) -> dict | None:
        sid = self.drives[did]["site"]
        return self.sites.get(sid) if sid else None

    def web_url(self, it: dict) -> str:
        path, cur = [], it
        while cur["parent"] is not None:
            path.append(cur["name"])
            cur = self.items[f"{it['drive']}:{cur['parent']}"]
        site = self.site_of(it["drive"])
        base = site["url"] if site else f"https://contoso-my.sharepoint.com/personal/{self.drives[it['drive']]['owner']}"
        return f"{base}/{quote(self.drives[it['drive']]['name'])}/" + "/".join(quote(p) for p in reversed(path))

    def drive_item(self, it: dict, shared_changed: bool = False) -> dict:
        if it["deleted"]:
            return {"id": it["id"], "deleted": {"state": "deleted"},
                    "parentReference": {"driveId": it["drive"], "id": it["parent"]}}
        out: dict[str, Any] = {
            "id": it["id"], "name": it["name"], "eTag": f'"{{{it["id"]}}},{it["seq"]}"',
            "cTag": f'"c:{{{it["id"]}}},{it["ctag"]}"', "createdDateTime": it["created"],
            "lastModifiedDateTime": it["modified"], "webUrl": self.web_url(it),
            "parentReference": {"driveId": it["drive"], "driveType": self.drives[it["drive"]]["driveType"],
                                "id": it["parent"]} if it["parent"] else {"driveId": it["drive"]},
        }
        if it["parent"] is None:
            out["root"] = {}
        if it["folder"]:
            out["folder"] = {"childCount": len(self.children[f"{it['drive']}:{it['id']}"])}
            out["size"] = 0
        else:
            data = it["text"].encode()
            out["file"] = {"mimeType": it["mime"],
                           "hashes": {"quickXorHash": base64.b64encode(hashlib.sha1(data).digest()[:20]).decode()}}
            out["size"] = len(data)
        if shared_changed:
            out["@microsoft.graph.sharedChanged"] = "True"
        return out

    # ------------------------------------------------------------------ truth (what SharePoint lets a signed-in user open)
    def user_groups(self, oid: str) -> set[str]:
        out, stack = set(), [oid]
        while stack:
            m = stack.pop()
            for g in self.groups.values():
                if m in g.get("members", []) and g["id"] not in out:
                    out.add(g["id"])
                    stack.append(g["id"])
        return out

    def _claim_grants(self, login: str, email: str | None, oid: str) -> bool:
        u = self.users[oid]
        low = unquote(login or "").lower()
        if low.startswith(EVERYONE_EXCEPT_EXTERNAL) or low.startswith(EVERYONE):
            return u.get("userType", "Member") == "Member"
        if "|federateddirectoryclaimprovider|" in low or low.startswith("c:0t.c|tenant|"):
            gid = low.rsplit("|", 1)[-1]
            return not gid.endswith("_o") and gid in self.user_groups(oid)
        addrs = {(u.get("upn") or "").lower(), (u.get("mail") or "").lower()}
        return low.rsplit("|", 1)[-1] in addrs or (email or "").lower() in addrs

    def _ident_grants(self, ident: dict, oid: str, site: dict | None) -> bool:
        u = self.users[oid]
        addrs = {(u.get("upn") or "").lower(), (u.get("mail") or "").lower()} - {""}
        if ident.get("siteGroup") and site:
            g = site["groups"].get(str(ident["siteGroup"]["id"]), {})
            return any(self._claim_grants(m.get("LoginName", ""), m.get("Email"), oid) for m in g.get("members", []))
        if ident.get("group"):
            return str(ident["group"].get("id", "")).lower() in self.user_groups(oid)
        if ident.get("user"):
            usr = ident["user"]
            return usr.get("id") == oid or (usr.get("email") or "").lower() in addrs
        if ident.get("siteUser"):
            return self._claim_grants(ident["siteUser"].get("loginName", ""), ident["siteUser"].get("email"), oid)
        return False

    def can_read(self, oid: str, it: dict) -> bool:
        site = self.site_of(it["drive"])
        u = self.users[oid]
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        for p in self.effective(it):
            if p.get("expirationDateTime") and p["expirationDateTime"] <= now:  # expired links grant nothing
                continue
            link = p.get("link")
            if link:
                scope = link.get("scope")
                if scope == "organization" and u.get("userType", "Member") == "Member":
                    return True
                if scope == "users" and any(self._ident_grants(i, oid, site)
                                            for i in p.get("grantedToIdentitiesV2", [])):
                    return True
                continue  # anonymous: only people holding the link; existingAccess: nobody new
            if p.get("grantedToV2") and self._ident_grants(p["grantedToV2"], oid, site):
                return True
            if any(self._ident_grants(i, oid, site) for i in p.get("grantedToIdentitiesV2", [])):
                return True
        return False

    def truth(self, oid: str) -> list[str]:
        with self.lock:
            return sorted(k for k, it in self.items.items()
                          if not it["folder"] and not it["deleted"] and self.can_read(oid, it))

    # ------------------------------------------------------------------ mutations
    def mutate(self, ops: list[dict]) -> None:
        with self.lock:
            for op in ops:
                key = f"{op['drive']}:{op['item']}" if "item" in op else None
                it = self.items.get(key) if key else None
                kind = op["op"]
                self.seq += 1
                if kind == "set_perms":
                    it["perms"] = [self._perm(p) for p in op["perms"]]
                    it["inherit"] = op.get("inherit", it["inherit"])
                    it["perm_seq"] = self.seq
                    it["seq"] = self.seq
                elif kind == "edit":
                    it["text"] = op["text"]
                    it["ctag"] += 1
                    it["modified"] = op.get("modified", "2026-06-01T00:00:00Z")
                    it["seq"] = self.seq
                elif kind == "rename":
                    it["name"] = op["name"]
                    it["seq"] = self.seq
                elif kind == "delete":
                    it["deleted"] = True
                    it["seq"] = self.seq
                    if it["folder"]:  # descendants vanish without their own delta entries
                        stack = list(self.children[key])
                        while stack:
                            c = self.items[f"{op['drive']}:{stack.pop()}"]
                            c["deleted"], c["silent"] = True, True
                            stack.extend(self.children[f"{op['drive']}:{c['id']}"])
                elif kind == "add":
                    node = op["node"]
                    self._add_item(op["drive"], node, op["parent"])
                elif kind == "group_members":
                    self.groups[op["group"]]["members"] = op["members"]
                elif kind == "site_group_members":
                    self.sites[op["site"]]["groups"][str(op["group"])]["members"] = op["members"]
                elif kind == "throttle_every":
                    self.throttle_every = int(op["n"])
                else:
                    raise ValueError(f"unknown op {kind}")


class Handler(BaseHTTPRequestHandler):
    tenant: Tenant
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):  # quiet
        pass

    # ------------------------------------------------------------------ plumbing
    def _send(self, status: int, body: Any = None, headers: dict | None = None, raw: bytes | None = None,
              ctype: str = "application/json") -> None:
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else b"")
        self.send_response(status)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _err(self, status: int, code: str, msg: str, headers: dict | None = None) -> None:
        self._send(status, {"error": {"code": code, "message": msg}}, headers)

    def _body(self) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def _base(self) -> str:
        return f"http://{self.headers.get('Host')}"

    def _count(self, name: str) -> None:
        t = self.tenant
        with t.lock:
            t.counts[name] = t.counts.get(name, 0) + 1

    def _throttle(self) -> bool:
        t = self.tenant
        with t.lock:
            t.requests += 1
            n = t.requests
        return bool(t.throttle_every) and n % t.throttle_every == 0

    def _auth(self, sharepoint: bool = False) -> bool:
        h = self.headers.get("Authorization") or ""
        if not h.startswith("Bearer fake."):
            self._err(401, "InvalidAuthenticationToken", "Access token is empty or invalid.")
            return False
        _, aud, method = h[len("Bearer "):].split(".", 2)
        if sharepoint and (aud != "sharepoint" or method != "cert"):
            self._send(401, {"error_description": "Unsupported app only token."})
            return False
        if not sharepoint and aud != "graph":
            self._err(401, "InvalidAuthenticationToken", "Invalid audience.")
            return False
        return True

    # ------------------------------------------------------------------ dispatch
    def do_GET(self):
        self._dispatch("GET", b"")

    def do_POST(self):
        self._dispatch("POST", self._body())

    def _dispatch(self, method: str, body: bytes) -> None:
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        path = u.path
        try:
            if path.startswith("/_admin/"):
                return self._admin(method, path, q, body)
            if "/oauth2/v2.0/token" in path or path.endswith("/.well-known/openid-configuration"):
                return self._login(method, path, body)
            if path.startswith("/sp/"):
                if not self._auth(sharepoint=True):
                    return
                return self._sharepoint(path[3:], q)
            if path.startswith("/download/"):
                return self._download(path)
            if not path.startswith("/v1.0/"):
                return self._err(404, "itemNotFound", "no such path")
            if not self._auth():
                return
            if self._throttle():
                return self._err(429, "TooManyRequests", "Too many requests.", {"Retry-After": "0"})
            if method == "POST" and path == "/v1.0/$batch":
                return self._batch(json.loads(body or b"{}"))
            status, out, headers = self._graph(method, path[len("/v1.0"):], q, body, dict(self.headers))
            if status in (301, 302):
                return self._send(status, None, headers)
            self._send(status, out, headers)
        except Exception as e:
            self._err(500, "generalException", f"{type(e).__name__}: {e}")

    # ------------------------------------------------------------------ login
    def _login(self, method: str, path: str, body: bytes) -> None:
        t = self.tenant
        tenant = path.strip("/").split("/")[0]
        if path.endswith("openid-configuration"):
            host = "https://login.microsoftonline.com"
            return self._send(200, {"token_endpoint": f"{host}/{tenant}/oauth2/v2.0/token",
                                    "authorization_endpoint": f"{host}/{tenant}/oauth2/v2.0/authorize",
                                    "issuer": f"{host}/{t.tenant_id}/v2.0",
                                    "token_endpoint_auth_methods_supported": ["client_secret_post",
                                                                              "private_key_jwt"]})
        f = {k: v[0] for k, v in parse_qs(body.decode()).items()}
        if tenant not in (t.tenant_id,) and tenant not in t.org_domains:
            return self._send(400, {"error": "invalid_request", "error_description":
                                    f"AADSTS90002: Tenant '{tenant}' not found."})
        if f.get("client_id") != t.client_id:
            return self._send(400, {"error": "unauthorized_client", "error_description":
                                    f"AADSTS700016: Application with identifier '{f.get('client_id')}' was not "
                                    "found in the directory."})
        how = "secret"
        if "client_assertion" in f:
            if not self._check_assertion(f["client_assertion"]):
                return self._send(401, {"error": "invalid_client", "error_description":
                                        "AADSTS700027: The certificate with identifier used to sign the client "
                                        "assertion is not registered on application."})
            how = "cert"
        elif f.get("client_secret") != t.client_secret:
            return self._send(401, {"error": "invalid_client", "error_description":
                                    "AADSTS7000215: Invalid client secret provided."})
        scope = f.get("scope", "")
        aud = "sharepoint" if ".sharepoint.com" in scope else "graph"
        self._count(f"token_{aud}_{how}")
        self._send(200, {"token_type": "Bearer", "expires_in": 3599, "ext_expires_in": 3599,
                         "access_token": f"fake.{aud}.{how}"})

    def _check_assertion(self, jwt: str) -> bool:
        t = self.tenant
        try:
            head_b, claims_b, sig_b = jwt.split(".")
            head = json.loads(_b64d(head_b))
            x5t = head.get("x5t#S256") or head.get("x5t")
            thumb = _b64d(x5t).hex()
            if t.cert_thumbprint and thumb not in (t.cert_thumbprint,) and \
                    t.cert_thumbprint_sha256 != thumb:
                return False
            if t.cert_pem:
                from cryptography import x509
                from cryptography.hazmat.primitives import hashes
                from cryptography.hazmat.primitives.asymmetric import padding
                pub = x509.load_pem_x509_certificate(t.cert_pem.encode()).public_key()
                alg = head.get("alg", "RS256")
                pad = padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH) \
                    if alg == "PS256" else padding.PKCS1v15()
                pub.verify(_b64d(sig_b), f"{head_b}.{claims_b}".encode(), pad, hashes.SHA256())
            claims = json.loads(_b64d(claims_b))
            return claims.get("iss") == t.client_id and claims.get("exp", 0) > time.time()
        except Exception as e:
            print(f"fake_graph: client assertion rejected: {type(e).__name__}: {e}", file=sys.stderr)
            return False

    # ------------------------------------------------------------------ admin
    def _admin(self, method: str, path: str, q: dict, body: bytes) -> None:
        t = self.tenant
        if path == "/_admin/mutate":
            t.mutate(json.loads(body)["ops"])
            return self._send(200, {"ok": True, "seq": t.seq})
        if path == "/_admin/stats":
            return self._send(200, {"counts": t.counts, "requests": t.requests})
        if path == "/_admin/truth":
            return self._send(200, {"readable": t.truth(q["user"])})
        if path == "/_admin/items":
            with t.lock:
                return self._send(200, {k: {"name": it["name"], "drive": it["drive"], "id": it["id"],
                                            "folder": bool(it["folder"]), "deleted": bool(it["deleted"])}
                                        for k, it in t.items.items()})
        self._err(404, "notFound", path)

    # ------------------------------------------------------------------ download
    def _download(self, path: str) -> None:
        _, _, did, iid = path.split("/", 3)
        it = self.tenant.item(unquote(did), unquote(iid))
        if it is None or it["deleted"]:
            return self._err(404, "itemNotFound", "gone")
        self._count("download")
        self._send(200, raw=it["text"].encode(), ctype=it["mime"])

    # ------------------------------------------------------------------ $batch
    def _batch(self, body: dict) -> None:
        reqs = body.get("requests") or []
        if len(reqs) > 20:
            return self._err(400, "BadRequest", "batch limit is 20")
        out = []
        for r in reqs:
            if self._throttle():
                out.append({"id": r["id"], "status": 429, "headers": {"Retry-After": "0"},
                            "body": {"error": {"code": "TooManyRequests", "message": "throttled"}}})
                continue
            u = urlparse(r["url"])
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            st, b, _h = self._graph(r.get("method", "GET"), u.path, q, b"", r.get("headers") or {})
            out.append({"id": r["id"], "status": st, "body": b})
        self._count("batch")
        self._send(200, {"responses": out})

    # ------------------------------------------------------------------ Graph
    def _page(self, items: list, q: dict, base: str, extra: dict | None = None) -> dict:
        start = int(q.get("$skiptoken", "0"))
        top = min(int(q.get("$top", PAGE)), 999)
        body: dict[str, Any] = {"value": items[start:start + top], **(extra or {})}
        if start + top < len(items):
            nq = {k: v for k, v in q.items() if k != "$skiptoken"}
            nq["$skiptoken"] = str(start + top)
            body["@odata.nextLink"] = f"{base}?{urlencode(nq)}"
        return body

    def _graph(self, method: str, path: str, q: dict, body: bytes, headers: dict) -> tuple[int, Any, dict]:
        t = self.tenant
        base = self._base() + "/v1.0"
        m = re.match(r"^/sites/([^/:]+):(/[^:]*)(?::(/.*))?$", unquote(path))
        if m:  # /sites/{hostname}:/{server-relative path}[:/rest]
            site = self._site(f"{m[1]}:{m[2]}")
            if site is None:
                return 404, {"error": {"code": "itemNotFound", "message": "Requested site could not be found"}}, {}
            path = f"/sites/{site['id']}{m[3] or ''}"
        parts = [unquote(p) for p in path.strip("/").split("/")]
        with t.lock:
            if parts == ["organization"]:
                if t.organization_forbidden:
                    return 403, {"error": {"code": "Authorization_RequestDenied",
                                           "message": "Insufficient privileges to complete the operation."}}, {}
                return 200, {"value": [{"id": t.tenant_id, "verifiedDomains": [
                    {"name": d, "isDefault": i == 0, "isInitial": False} for i, d in enumerate(t.org_domains)]}]}, {}
            if parts == ["sites", "getAllSites"] or (parts == ["sites"] and q.get("search")):
                sites = [{"id": s["id"], "webUrl": s["url"], "displayName": s["name"], "name": s["name"]}
                         for s in t.sites.values()]
                return 200, self._page(sites, q, base + path), {}
            if len(parts) >= 2 and parts[0] == "sites":
                site = self._site(parts[1])
                if site is None:
                    return 404, {"error": {"code": "itemNotFound", "message": "Requested site could not be found"}}, {}
                if len(parts) == 2:
                    return 200, {"id": site["id"], "webUrl": site["url"], "displayName": site["name"]}, {}
                if parts[2] == "drives":
                    ds = [{"id": d, "name": t.drives[d]["name"], "driveType": "documentLibrary",
                           "webUrl": f"{site['url']}/{quote(t.drives[d]['name'])}"} for d in site["drives"]]
                    return 200, self._page(ds, q, base + path), {}
            if parts and parts[0] == "users":
                return self._users(parts, q, base, path, body)
            if len(parts) >= 2 and parts[0] == "drives":
                return self._drive(parts, q, base, path, headers)
        return 404, {"error": {"code": "itemNotFound", "message": f"no route {path}"}}, {}

    def _site(self, ref: str) -> dict | None:
        t = self.tenant
        if ref in t.sites:
            return t.sites[ref]
        if ":" in ref:  # hostname:/server-relative-path (the trailing colon of "path:" already split off)
            host, _, rel = ref.partition(":")
            rel = rel.rstrip(":")
            for s in t.sites.values():
                u = urlparse(s["url"])
                if u.netloc == host and u.path.rstrip("/") == rel.rstrip("/"):
                    return s
        return None

    def _users(self, parts, q, base, path, body) -> tuple[int, Any, dict]:
        t = self.tenant
        if len(parts) == 1:
            us = [{"id": u["id"], "userPrincipalName": u.get("upn"), "mail": u.get("mail"),
                   "userType": u.get("userType", "Member"), "accountEnabled": True} for u in t.users.values()]
            return 200, self._page(us, q, base + path), {}
        ref = parts[1].lower()
        u = next((x for x in t.users.values() if ref in (x["id"], (x.get("upn") or "").lower(),
                                                        (x.get("mail") or "").lower())), None)
        if u is None:
            return 404, {"error": {"code": "Request_ResourceNotFound", "message": "user not found"}}, {}
        if len(parts) == 2:
            return 200, {"id": u["id"], "userPrincipalName": u.get("upn"), "mail": u.get("mail"),
                         "userType": u.get("userType", "Member")}, {}
        if parts[2] == "drive":
            d = next((d for d in t.drives.values() if d["owner"] == u["id"]), None)
            if d is None:
                return 404, {"error": {"code": "ResourceNotFound", "message": "User's mysite not found."}}, {}
            return 200, {"id": d["id"], "name": d["name"], "driveType": "business"}, {}
        if parts[2] == "checkMemberGroups":
            want = json.loads(body or b"{}").get("groupIds") or []
            mine = t.user_groups(u["id"])
            return 200, {"value": [g for g in want if g in mine]}, {}
        return 404, {"error": {"code": "itemNotFound", "message": "no route"}}, {}

    def _drive(self, parts, q, base, path, headers) -> tuple[int, Any, dict]:
        t = self.tenant
        did = parts[1]
        if did not in t.drives:
            return 404, {"error": {"code": "itemNotFound", "message": "drive not found"}}, {}
        drive = t.drives[did]
        if parts[2:] == ["root", "delta"] or (len(parts) == 4 and parts[2] == "root" and parts[3].startswith("delta")):
            return self._delta(did, q, base + path, headers)
        if len(parts) >= 3 and parts[2] == "root":
            parts = [parts[0], did, "items", drive["root"], *parts[3:]]
        if len(parts) >= 4 and parts[2] == "items":
            it = t.item(did, parts[3])
            if it is None or it["deleted"]:
                return 404, {"error": {"code": "itemNotFound", "message": "The resource could not be found."}}, {}
            if len(parts) == 4:
                return 200, t.drive_item(it), {}
            if parts[4] == "permissions":
                self._count("permissions")
                return 200, {"value": t.effective(it)}, {}
            if parts[4] == "children":
                kids = [t.drive_item(t.items[f"{did}:{c}"]) for c in t.children[f"{did}:{it['id']}"]
                        if not t.items[f"{did}:{c}"]["deleted"]]
                self._count("children")
                return 200, self._page(kids, q, base + "/" + "/".join(parts)), {}
            if parts[4] == "content":
                return 302, None, {"Location": f"{self._base()}/download/{quote(did)}/{quote(it['id'])}"}
        return 404, {"error": {"code": "itemNotFound", "message": "no route"}}, {}

    def _delta(self, did: str, q: dict, base: str, headers: dict) -> tuple[int, Any, dict]:
        t = self.tenant
        self._count("delta")
        token = q.get("token")
        since = int(token) if token and token.isdigit() else 0
        prefer = " ".join(v for k, v in headers.items() if k.lower() == "prefer").lower()
        show_sharing = "deltashowsharingchanges" in prefer
        snap = q.get("snap")
        if snap is None:  # a delta round is pinned to the sequence it started at (pages are a stable snapshot)
            snap = str(t.seq)
        ups = int(snap)
        changed = sorted((it for k, it in t.items.items()
                          if k.startswith(did + ":") and since < it["seq"] <= ups and not it.get("silent")
                          and not (since == 0 and it["deleted"])), key=lambda it: (it["seq"], it["id"]))
        items = [t.drive_item(it, shared_changed=show_sharing and since > 0 and it["perm_seq"] > since)
                 for it in changed]
        start = int(q.get("$skiptoken", "0"))
        top = min(int(q.get("$top", PAGE)), 999)
        body: dict[str, Any] = {"value": items[start:start + top]}
        nq = {k: v for k, v in q.items() if k not in ("$skiptoken", "token", "snap")}
        if start + top < len(items):
            body["@odata.nextLink"] = f"{base}?{urlencode({**nq, 'token': str(since), 'snap': snap, '$skiptoken': str(start + top)})}"
        else:
            body["@odata.deltaLink"] = f"{base}?{urlencode({**nq, 'token': snap})}"
        return 200, body, {}

    # ------------------------------------------------------------------ SharePoint REST
    def _sharepoint(self, path: str, q: dict) -> None:
        t = self.tenant
        m = re.match(r"^(?P<site>/.*?)/_api/web/sitegroups(?:/getbyid\((?P<gid>\d+)\)/users)?$", path)
        if not m:
            return self._send(404, {"odata.error": {"code": "-1", "message": {"value": "not found"}}})
        site = next((s for s in t.sites.values() if urlparse(s["url"]).path.rstrip("/") == m["site"].rstrip("/")),
                    None)
        if site is None:
            return self._send(404, {"odata.error": {"code": "-1", "message": {"value": "site not found"}}})
        self._count("sp_rest")
        if m["gid"] is None:
            return self._send(200, {"value": [{"Id": int(k), "Title": g.get("title", k)}
                                              for k, g in site["groups"].items()]})
        g = site["groups"].get(m["gid"])
        if g is None:
            return self._send(404, {"odata.error": {"code": "-2146232832", "message": {"value": "Group cannot be found."}}})
        return self._send(200, {"value": g.get("members", [])})


# ------------------------------------------------------------------------------------------------ synthetic tenant
def synthetic(n_items: int, *, drives: int = 20, folders_per_drive: int = 50, seed: int = 7) -> dict:
    """A tenant with `n_items` files across `drives` document libraries in 4 sites, `folders_per_drive` folders
    each; permission mix: most inherit the library (site groups), 10 % of folders break inheritance (an Entra
    group), 2 % of files carry a specific-people link, 1 % an organization link, 0.5 % an anonymous link."""
    import random

    rnd = random.Random(seed)
    users = [{"id": f"00000000-0000-0000-0000-{i:012d}", "upn": f"user{i}@contoso.example",
              "mail": f"user{i}@contoso.example", "userType": "Member"} for i in range(200)]
    groups = [{"id": f"10000000-0000-0000-0000-{g:012d}", "displayName": f"Group {g}",
               "members": [u["id"] for u in rnd.sample(users, 20)]} for g in range(30)]
    sites, per_drive = [], max(1, n_items // drives)
    item_no = 0
    for s in range(4):
        sc = f"{s:08d}-aaaa-bbbb-cccc-000000000000"
        site = {"id": f"contoso.sharepoint.com,{sc},{s:08d}-dddd-eeee-ffff-000000000000",
                "url": f"https://contoso.sharepoint.com/sites/site{s}", "name": f"Site {s}",
                "groups": {"3": {"title": "Owners", "members": [{"LoginName": f"i:0#.f|membership|user{s}@contoso.example",
                                                                  "Email": f"user{s}@contoso.example"}]},
                           "5": {"title": "Members", "members": [{"LoginName": f"c:0o.c|federateddirectoryclaimprovider|{groups[s]['id']}"}]}},
                "drives": []}
        for d in range(drives // 4):
            did = f"b!{s:02d}{d:04d}" + "x" * 20
            folders = []
            for f in range(folders_per_drive):
                files = []
                for _ in range(per_drive // folders_per_drive):
                    item_no += 1
                    r = rnd.random()
                    perms = []
                    if r < 0.02:
                        perms = [{"roles": ["read"], "link": {"scope": "users", "type": "view"},
                                  "grantedToIdentitiesV2": [{"user": {"id": users[item_no % 200]["id"],
                                                                      "email": users[item_no % 200]["mail"]}}]}]
                    elif r < 0.03:
                        perms = [{"roles": ["read"], "link": {"scope": "organization", "type": "view"}}]
                    elif r < 0.035:
                        perms = [{"roles": ["read"], "link": {"scope": "anonymous", "type": "view"}}]
                    files.append({"name": f"doc-{item_no:07d}.txt", "perms": perms,
                                  "text": f"Synthetic document {item_no} about topic {item_no % 97} in folder {f}."})
                folder = {"name": f"folder-{f:03d}", "children": files}
                if rnd.random() < 0.10:
                    folder["inherit"] = False
                    folder["perms"] = [{"roles": ["write"], "grantedToV2": {"group": {"id": groups[f % 30]["id"],
                                                                                         "displayName": "g"}}}]
                folders.append(folder)
            site["drives"].append({"id": did, "name": f"Library {d}", "root": {"name": "root", "children": folders,
                "perms": [{"roles": ["owner"], "grantedToV2": {"siteGroup": {"id": "3", "displayName": "Owners"}}},
                          {"roles": ["write"], "grantedToV2": {"siteGroup": {"id": "5", "displayName": "Members"}}}]}})
        sites.append(site)
    return {"users": users, "groups": groups, "sites": sites, "org_domains": ["contoso.example"]}


def serve(data: dict, port: int = 0) -> tuple[ThreadingHTTPServer, Tenant]:
    tenant = Tenant(data)
    if data.get("certificate_pem_public"):
        from cryptography import x509
        from cryptography.hazmat.primitives import serialization
        der = x509.load_pem_x509_certificate(data["certificate_pem_public"].encode()).public_bytes(
            serialization.Encoding.DER)
        tenant.cert_thumbprint = hashlib.sha1(der).hexdigest()
        tenant.cert_thumbprint_sha256 = hashlib.sha256(der).hexdigest()
    else:
        tenant.cert_thumbprint_sha256 = ""
    handler = type("H", (Handler,), {"tenant": tenant})
    srv = ThreadingHTTPServer(("127.0.0.1", port), handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, tenant


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fixture")
    ap.add_argument("--synthetic", type=int)
    ap.add_argument("--port", type=int, default=0)
    a = ap.parse_args(argv)
    if a.fixture:
        with open(a.fixture) as f:
            data = json.load(f)
    else:
        data = synthetic(a.synthetic or 1000)
    srv, _ = serve(data, a.port)
    print(f"PORT {srv.server_address[1]}", flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
