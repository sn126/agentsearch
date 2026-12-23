"""Google Drive connector (Drive v3 + changes feed). Auth: a service account with domain-wide delegation, or an
OAuth access token the backend obtains from the stored refresh token before every op (`config.access_token`)."""
import base64
import hashlib
import json
import sys
import time
from collections.abc import Iterator
from typing import Any

import httpx

from agentsearch_connectors import extract

API = "https://www.googleapis.com/drive/v3"
SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]
FOLDER = "application/vnd.google-apps.folder"
EXPORTS = {
    "application/vnd.google-apps.document": "text/plain",
    "application/vnd.google-apps.spreadsheet": "text/csv",
    "application/vnd.google-apps.presentation": "text/plain",
}
TEXT_MIMES = ("text/", "application/json")
FILE_FIELDS = "id,name,mimeType,size,modifiedTime,version,webViewLink,trashed,md5Checksum,permissions(type,role,emailAddress,domain,allowFileDiscovery)"
CONFIG_SCHEMA = {
    "type": "object",
    "anyOf": [{"required": ["service_account_json", "impersonate"]}, {"required": ["access_token"]}],
    "properties": {
        "service_account_json": {"type": "string", "description": "service account key JSON"},
        "impersonate": {"type": "string", "description": "workspace user to impersonate"},
        "access_token": {"type": "string", "description": "OAuth access token (supplied by the backend per op)"},
        "drive_id": {"type": "string", "description": "optional shared drive id"},
    },
}

CONSOLE = "https://console.cloud.google.com"
DWD_URL = "https://admin.google.com/ac/owl/domainwidedelegation"
KEY_CREATE_URL = f"{CONSOLE}/iam-admin/serviceaccounts/create"
SA_KEY_FIELDS = ["client_email", "private_key", "project_id", "client_id"]
KEY_STEPS = [
    {"text": "Create or pick a Google Cloud project.", "url": f"{CONSOLE}/projectcreate"},
    {"text": "Turn on the Google Drive API (and the Admin SDK, used for group sync later).",
     "url": f"{CONSOLE}/flows/enableapi?apiid=drive.googleapis.com,admin.googleapis.com"},
    {"text": "Create a service account. It needs no roles.", "url": KEY_CREATE_URL},
    {"text": "Open the service account, Keys tab, Add key, Create new key, JSON. The file downloads; choose it here."},
    {"text": "If Google says key creation is disabled by an organization policy "
             "(iam.disableServiceAccountKeyCreation), use Sign in with Google instead, or ask your Google Cloud admin."},
]
DWD_STEPS = [
    {"text": "A Google Workspace super admin opens Domain-wide delegation in the Google Admin console.",
     "url": DWD_URL},
    {"text": "Add new, then paste the Client ID.", "copy": "{service_account_json.client_id}"},
    {"text": "Paste the OAuth scopes.", "copy": "{@scopes}"},
    {"text": "Click Authorize; changes can take a few minutes, occasionally up to 24 hours."},
]
CREDENTIAL_CHECKS = [
    {"id": "key_format", "label": "Key file is a service account key"},
    {"id": "token", "label": "Google issues a token for the key"},
    {"id": "drive_api", "label": "Google Drive API is on and answers"},
    {"id": "shared_drive", "label": "Shared drive is reachable (if one is set)"},
]
OAUTH_CHECKS = [
    {"id": "token", "label": "Google sign-in is still valid"},
    {"id": "drive_api", "label": "Google Drive API answers"},
]
MANIFEST = {
    "kind": "gdrive", "title": "Google Drive",
    "summary": "Docs, Sheets, Slides and files, with their sharing permissions.",
    "methods": [
        {"id": "oauth", "label": "Sign in with Google", "recommended": True, "provider": "google",
         "scopes": ["https://www.googleapis.com/auth/drive.readonly", "openid", "email"],
         "description": "Index the files your Google account can see. One click if you are already signed in to "
                        "Google.",
         "coverage": "Files your account can open",
         "checks": OAUTH_CHECKS},
        {"id": "credentials", "label": "Service account key", "recommended": False, "scopes": SCOPES,
         "description": "For admins who manage their own Google Cloud project. Indexes the whole organization.",
         "coverage": "Everything in your Google Workspace",
         "fields": [
             {"key": "service_account_json", "label": "Service account key file", "type": "file", "required": True,
              "accept": ".json,application/json", "parse": "json",
              "expect": {"type": "service_account", "has": SA_KEY_FIELDS},
              "help": "The JSON key file of a Google Cloud service account.",
              "how_to_get": {"summary": "Create a service account in your Google Cloud project and download a JSON "
                                        "key for it.",
                             "steps": KEY_STEPS,
                             "docs_url": "https://cloud.google.com/iam/docs/keys-create-delete"}},
             {"key": "impersonate", "label": "Act as user", "type": "email", "required": True,
              "placeholder": "admin@example.com",
              "help": "An admin or any user in your domain; the key acts as this user to list the organization's "
                      "files.",
              "how_to_get": {"summary": "Any user in your Google Workspace domain, usually an admin.",
                             "steps": [{"text": "Use your own Google Workspace address, or an admin's."}]}},
             {"key": "drive_id", "label": "Shared drive ID", "type": "text", "required": False,
              "placeholder": "0AB...",
              "help": "Optional. Leave empty to index everything the user can see.",
              "how_to_get": {"summary": "The last part of the shared drive's address in Google Drive.",
                             "steps": [{"text": "Open the shared drive in Google Drive; the ID is the part of the "
                                                "address after /folders/.",
                                        "url": "https://drive.google.com/drive/shared-drives"}]}},
         ],
         "next_steps": [
             {"text": "Turn on the Drive API for {service_account_json.project_id}",
              "url": f"{CONSOLE}/apis/library/drive.googleapis.com?project={{service_account_json.project_id}}"},
             {"text": "A Google Workspace super admin opens Domain-wide delegation in the Google Admin console and "
                      "clicks Add new.", "url": DWD_URL},
             {"text": "Client ID", "copy": "{service_account_json.client_id}"},
             {"text": "OAuth scopes", "copy": "{@scopes}"},
             {"text": "Click Authorize; changes can take a few minutes, occasionally up to 24 hours."},
         ],
         "handoff": {"label": "Ask your Google Workspace admin to authorize the key", "steps": DWD_STEPS,
                     "values": ["service_account_json.client_id", "@scopes"]},
         "checks": CREDENTIAL_CHECKS},
    ],
    "checks": CREDENTIAL_CHECKS,
}

# Overridable in tests: builds the HTTP client used for every Google call.
_transport: httpx.BaseTransport | None = None


def http_client() -> httpx.Client:
    return httpx.Client(timeout=60, transport=_transport)


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def access_token(client: httpx.Client, config: dict, subject: str | None = None) -> str:
    """Service-account JWT bearer flow, impersonating `subject` (default config.impersonate)."""
    from google.auth.crypt import RSASigner

    info = config["service_account_json"]
    info = json.loads(info) if isinstance(info, str) else info
    now = int(time.time())
    claims = {"iss": info["client_email"], "sub": subject or config["impersonate"], "scope": " ".join(SCOPES),
              "aud": info.get("token_uri", "https://oauth2.googleapis.com/token"), "iat": now, "exp": now + 3000}
    head = {"alg": "RS256", "typ": "JWT", "kid": info.get("private_key_id", "")}
    signing = f"{_b64(json.dumps(head).encode())}.{_b64(json.dumps(claims).encode())}"
    sig = RSASigner.from_string(info["private_key"]).sign(signing.encode())
    r = client.post(claims["aud"], data={
        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": f"{signing}.{_b64(sig)}"})
    r.raise_for_status()
    return r.json()["access_token"]


def principals(permissions: list[dict] | None) -> list[str]:
    """Drive permissions -> ACL principals, never wider than Drive itself.
    - `anyone` discoverable (public on the web) -> `public` (every workspace member).
    - `domain` discoverable (anyone at d can search for it) -> `domain:<d>`; the backend grants that principal only
      to members whose email domain the operator verified for the workspace.
    - Link-only sharing (`allowFileDiscovery` false or absent, for `anyone` or `domain`) grants nothing here: in
      Drive those people need the link, so only the explicit user/group permissions count."""
    out: set[str] = set()
    for p in permissions or []:
        t, email = p.get("type"), (p.get("emailAddress") or "").strip().lower()
        discoverable = p.get("allowFileDiscovery") is True
        if t == "anyone":
            if discoverable:
                out.add("public")
        elif t == "domain":
            dom = (p.get("domain") or "").strip().lower()
            if discoverable and dom:
                out.add(f"domain:{dom}")
        elif t == "user" and email:
            out.add(f"user:{email}")
        elif t == "group" and email:
            out.add(f"group:{email}")
    return sorted(out)


def uses_oauth(config: dict) -> bool:
    return bool(config.get("access_token")) and not config.get("service_account_json")


class Drive:
    def __init__(self, client: httpx.Client, config: dict, subject: str | None = None, token: str | None = None):
        self.c, self.config = client, config
        self.token = token or (config["access_token"] if uses_oauth(config) else access_token(client, config, subject))
        self.downloads = 0

    def get(self, path: str, **params: Any) -> httpx.Response:
        return self.c.get(f"{API}/{path}", params=params, headers={"Authorization": f"Bearer {self.token}"})

    def list_params(self) -> dict:
        p: dict[str, Any] = {"supportsAllDrives": "true", "includeItemsFromAllDrives": "true"}
        if self.config.get("drive_id"):
            p["driveId"] = self.config["drive_id"]
        return p

    def start_token(self) -> str:
        r = self.get("changes/startPageToken", **self.list_params())
        r.raise_for_status()
        return r.json()["startPageToken"]

    def text_of(self, f: dict) -> str:
        """Text of a file; raises extract.Skip (unsupported type, too large, no text) or SkipFile (Google refused)."""
        mime = f.get("mimeType", "")
        if mime.startswith("application/vnd.google-apps.") and mime not in EXPORTS:
            raise extract.Skip("unsupported", mime.removeprefix("application/vnd.google-apps."))
        kind = None if mime in EXPORTS or mime.startswith(TEXT_MIMES) else extract.kind_for(mime, f.get("name"))
        if mime not in EXPORTS and not mime.startswith(TEXT_MIMES):
            if kind is None:
                raise extract.Skip("unsupported", mime or "unknown type")
            if kind == "pdf" and not extract.pdf_available():
                raise extract.Skip("unsupported", "PDF support is not installed")
        size = int(f.get("size") or 0)
        if size > extract.MAX_BYTES:
            raise extract.Skip("too_large", f"{size // (1024 * 1024)} MB (limit {extract.MAX_BYTES // (1024 * 1024)} MB)")
        if mime in EXPORTS:
            data = self.download(f"files/{f['id']}/export", mimeType=EXPORTS[mime])
        else:
            data = self.download(f"files/{f['id']}", alt="media", supportsAllDrives="true")
        if kind:
            return extract.extract(kind, data)
        return data.decode("utf-8", errors="replace")[:extract.MAX_CHARS]

    def download(self, path: str, **params: Any) -> bytes:
        """Body of a GET, at most extract.MAX_BYTES (raises Skip too_large past it)."""
        self.downloads += 1
        with self.c.stream("GET", f"{API}/{path}", params=params,
                           headers={"Authorization": f"Bearer {self.token}"}) as r:
            if r.status_code >= 400:
                r.read()
                reason = _reason(r)
                if r.status_code in (400, 403, 404) and reason not in RETRYABLE_REASONS:
                    if reason == "exportSizeLimitExceeded":
                        raise extract.Skip("too_large", "Google exports at most 10 MB")
                    raise SkipFile(f"{r.status_code} {reason or 'error'}")
                r.raise_for_status()
            buf = bytearray()
            for chunk in r.iter_bytes():
                buf += chunk
                if len(buf) > extract.MAX_BYTES:
                    raise extract.Skip("too_large", f"over {extract.MAX_BYTES // (1024 * 1024)} MB")
            return bytes(buf)


# Per-file refusals (export too large, owner blocked download, file gone) skip that file; rate limits still fail
# the batch so the workflow retries it.
RETRYABLE_REASONS = {"rateLimitExceeded", "userRateLimitExceeded", "dailyLimitExceeded", "backendError"}


class SkipFile(Exception):
    pass


def _reason(r: httpx.Response) -> str:
    try:
        err = r.json().get("error") or {}
        return ((err.get("errors") or [{}])[0].get("reason") or err.get("status") or "")
    except (ValueError, AttributeError):
        return ""


# Bump to force every file to be downloaded and extracted again (extraction or ACL mapping changed).
REVISION_SALT = "1"
LIST_CAP = 2000  # files listed per read call; unchanged files cost a list entry, not a download


def revision(f: dict) -> str:
    """Revision key of a Drive file as listed, decided before any download. Covers the content (md5Checksum for
    binary files; modifiedTime and the monotonic `version` for Google files), the title, the type and the mapped
    ACL principals: permission changes do not touch modifiedTime, so they must be part of the key."""
    parts = [REVISION_SALT, f.get("md5Checksum") or "", f.get("modifiedTime") or "", str(f.get("version") or ""),
             f.get("name") or "", f.get("mimeType") or "", str(f.get("size") or ""),
             "\n".join(principals(f.get("permissions")))]
    return hashlib.sha256("\x00".join(parts).encode()).hexdigest()[:32]


def _skip(f: dict, reason: str, detail: str, rev: str | None = None) -> dict:
    print(f"skip {f.get('id')} ({f.get('mimeType')}) {reason}: {detail}", file=sys.stderr)
    return {"type": "skip", "source_id": f["id"], "title": f.get("name", ""), "uri": f.get("webViewLink"),
            "content_type": f.get("mimeType", ""), "reason": reason, "detail": detail[:200], "revision": rev}


def _retryable(e: httpx.HTTPStatusError) -> bool:
    """Rate limits fail the batch (the workflow retries it with backoff); other per-file HTTP errors skip the file."""
    return e.response.status_code == 429 or _reason(e.response) in RETRYABLE_REASONS


def _record(d: Drive, f: dict, rev: str | None = None) -> dict | None:
    """One file -> record or skip. A single bad file never fails the batch: anything but a rate limit or a
    network failure (both systemic) becomes a skip record with a reason."""
    if f.get("mimeType") == FOLDER:
        return None
    try:
        text = d.text_of(f)
    except SkipFile as e:
        return _skip(f, "export_refused", str(e), rev)
    except extract.Skip as e:
        return _skip(f, e.reason, e.detail, rev)
    except httpx.HTTPStatusError as e:
        if _retryable(e):
            raise
        # 5xx on one file: not recorded with a revision, so the next sync tries it again
        return _skip(f, "fetch_failed", f"HTTP {e.response.status_code} {_reason(e.response)}".strip())
    except httpx.TransportError:
        raise
    except Exception as e:
        return _skip(f, "extract_failed", f"{type(e).__name__}: {e}", rev)
    return {"type": "record", "doc": {
        "source_id": f["id"], "title": f.get("name", ""), "uri": f.get("webViewLink"), "text": text,
        "source_updated_at": f.get("modifiedTime"), "acl": principals(f.get("permissions")),
        "content_type": f.get("mimeType", ""), "revision": rev}}


def spec(_: dict) -> Iterator[dict]:
    yield {"type": "spec", "config_schema": CONFIG_SCHEMA, "manifest": MANIFEST}


# ---------------------------------------------------------------- diagnose


class _Fail(Exception):
    def __init__(self, message: str, fix: dict | None = None, status: str = "fail"):
        super().__init__(message)
        self.message, self.fix, self.status = message, fix, status


def _google_error(r: httpx.Response) -> tuple[str, str, list[str]]:
    """(error code, description, reasons) from an OAuth or API error body."""
    try:
        body = r.json()
    except ValueError:
        return "", r.text[:300], []
    if not isinstance(body, dict):
        return "", str(body)[:300], []
    err = body.get("error")
    if isinstance(err, str):  # OAuth token endpoint
        return err, str(body.get("error_description") or ""), []
    if isinstance(err, dict):  # Google API error
        reasons = [e.get("reason", "") for e in err.get("errors") or [] if isinstance(e, dict)]
        reasons += [d.get("reason", "") for d in err.get("details") or [] if isinstance(d, dict)]
        return str(err.get("status") or ""), str(err.get("message") or ""), [x for x in reasons if x]
    return "", r.text[:300], []


def _parse_key(config: dict) -> dict:
    raw = config.get("service_account_json")
    try:
        info = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        info = None
    fix = {"label": "How to create a key", "url": KEY_CREATE_URL}
    if not isinstance(info, dict):
        raise _Fail("This is not a service account key file (it is not JSON)", fix)
    if info.get("type") != "service_account":
        raise _Fail("This is not a service account key file (type is not service_account)", fix)
    missing = [k for k in SA_KEY_FIELDS if not info.get(k)]
    if missing:
        raise _Fail(f"This is not a service account key file (missing {', '.join(missing)})", fix)
    if not str(config.get("impersonate") or "").strip():
        raise _Fail("Enter the Google Workspace user the key acts as")
    return info


def _token_check(c: httpx.Client, config: dict, info: dict) -> str:
    try:
        return access_token(c, config)
    except httpx.HTTPStatusError as e:
        code, desc, _ = _google_error(e.response)
        low = desc.lower()
        if code == "unauthorized_client":
            raise _Fail(f"Google has not authorized client ID {info['client_id']} for these scopes yet. A Workspace "
                        "super admin adds it under domain-wide delegation; changes can take up to 24 hours.",
                        {"label": "Open domain-wide delegation", "url": DWD_URL}, status="pending") from None
        if code == "invalid_grant" and ("invalid email" in low or "user id" in low):
            raise _Fail(f"{config['impersonate']} is not a user in your Google Workspace") from None
        if code == "invalid_grant" and ("signature" in low or "key" in low and ("not found" in low or "disabled"
                                                                                   in low or "invalid" in low)):
            raise _Fail("This key was deleted or disabled; create a new one",
                        {"label": "Open service accounts",
                         "url": f"{CONSOLE}/iam-admin/serviceaccounts?project={info['project_id']}"}) from None
        raise _Fail(f"Google refused the token request: {code or e.response.status_code}"
                    + (f": {desc}" if desc else "")) from None
    except (ValueError, TypeError) as e:  # private key cannot be loaded
        raise _Fail(f"The private key in the key file cannot be used: {type(e).__name__}",
                    {"label": "How to create a key", "url": KEY_CREATE_URL}) from None


def _drive_api_check(d: "Drive", project_id: str | None) -> None:
    r = d.get("files", pageSize=1, **d.list_params())
    if r.status_code == 200:
        return
    code, desc, reasons = _google_error(r)
    if r.status_code == 401 and uses_oauth(d.config):
        raise _Fail("Access was revoked; reconnect")
    if r.status_code == 403 and ({"accessNotConfigured", "SERVICE_DISABLED"} & set(reasons)
                                 or "has not been used in project" in desc or "is disabled" in desc):
        pid = project_id or _project_from(desc)
        url = f"{CONSOLE}/apis/library/drive.googleapis.com" + (f"?project={pid}" if pid else "")
        raise _Fail(f"The Drive API is off for project {pid or '(unknown)'}",
                    {"label": "Turn on the Drive API", "url": url})
    raise _Fail(f"Google Drive answered HTTP {r.status_code}" + (f": {desc}" if desc else ""))


def _project_from(desc: str) -> str | None:
    words = desc.replace(".", " ").split()
    for i, w in enumerate(words[:-1]):
        if w == "project" and words[i + 1].isdigit():
            return words[i + 1]
    return None


def _shared_drive_check(d: "Drive", impersonate: str) -> None:
    r = d.get(f"drives/{d.config['drive_id']}")
    if r.status_code == 200:
        return
    if r.status_code == 404:
        raise _Fail(f"Shared drive not found, or {impersonate} is not a member")
    _, desc, _ = _google_error(r)
    raise _Fail(f"Google Drive answered HTTP {r.status_code}" + (f": {desc}" if desc else ""))


def diagnose(payload: dict) -> Iterator[dict]:
    """One record per check, in order; after the first non-ok result the rest are `skipped`."""
    config = payload.get("config") or {}
    oauth = uses_oauth(config)
    checks = OAUTH_CHECKS if oauth else CREDENTIAL_CHECKS
    stopped = False
    state: dict[str, Any] = {}
    with http_client() as c:
        for chk in checks:
            rec = {"type": "diagnostic", "id": chk["id"], "label": chk["label"]}
            if stopped:
                yield {**rec, "status": "skipped", "message": ""}
                continue
            try:
                msg = _run_check(c, chk["id"], config, oauth, state)
                yield {**rec, "status": "ok" if msg is not None else "skipped", "message": msg or ""}
            except _Fail as f:
                stopped = True
                yield {**rec, "status": f.status, "message": f.message, **({"fix": f.fix} if f.fix else {})}
            except httpx.HTTPError as e:
                stopped = True
                yield {**rec, "status": "fail", "message": f"Could not reach Google: {type(e).__name__}"}


def _run_check(c: httpx.Client, cid: str, config: dict, oauth: bool, state: dict) -> str | None:
    """Returns the ok message, None for "not applicable" (skipped), or raises _Fail."""
    if cid == "key_format":
        state["info"] = _parse_key(config)
        return f"Key for {state['info']['client_email']} in project {state['info']['project_id']}"
    if cid == "token":
        if oauth:
            return "Signed in"
        state["token"] = _token_check(c, config, state["info"])
        return f"Acting as {config['impersonate']}"
    if cid == "drive_api":
        d = state["drive"] = Drive(c, config, token=state.get("token"))
        _drive_api_check(d, (state.get("info") or {}).get("project_id"))
        return "Drive answered"
    if cid == "shared_drive":
        if not config.get("drive_id"):
            return None
        _shared_drive_check(state["drive"], config.get("impersonate", ""))
        return "Shared drive found"
    raise _Fail(f"unknown check {cid}")


def check(payload: dict) -> Iterator[dict]:
    """Compatibility: ok when every diagnostic is ok or skipped."""
    diags = list(diagnose(payload))
    bad = next((d for d in diags if d["status"] not in ("ok", "skipped")), None)
    yield {"type": "check", "ok": bad is None, "message": bad["message"] if bad else ""}


def read(payload: dict) -> Iterator[dict]:
    """Checkpoint: {mode: "list"|"changes", page_token, start_token}.
    First sync: files.list (full) with the changes start token captured beforehand so no change is missed;
    afterwards: changes.list from the saved token.

    `known` ({source_id: revision}, from the backend) is the change-detection manifest: a listed file whose revision
    matches is emitted as an `unchanged` record and never downloaded. Records stream out as they are produced; a call
    stops after the page on which it has emitted `max_records` fetched files (or LIST_CAP listed files), and the
    checkpoint record is always last. Stats on the checkpoint record: listed, fetched (records + skips), unchanged,
    downloaded (HTTP downloads/exports actually made)."""
    config = payload["config"]
    cp = payload.get("checkpoint") or {}
    max_records = int(payload.get("max_records") or 200)
    known: dict[str, str] = payload.get("known") or {}
    page_size = max(1, min(100, max_records))
    stats = {"listed": 0, "fetched": 0, "unchanged": 0, "downloaded": 0}

    def emit(f: dict) -> Iterator[dict]:
        if f.get("mimeType") == FOLDER:
            return
        stats["listed"] += 1
        rev = revision(f)
        if known.get(f["id"]) == rev:
            stats["unchanged"] += 1
            yield {"type": "unchanged", "source_id": f["id"], "revision": rev}
            return
        rec = _record(d, f, rev)
        if rec:
            stats["fetched"] += 1
            yield rec

    with http_client() as c:
        d = Drive(c, config)
        mode = cp.get("mode")
        start_token = cp.get("start_token")
        token = cp.get("page_token")
        if mode is None:
            start_token, mode, token = d.start_token(), "list", None
        done = False
        while True:
            if mode == "list":
                params = {**d.list_params(), "pageSize": page_size, "fields": f"nextPageToken,files({FILE_FIELDS})",
                          "q": "trashed=false"}
                if d.config.get("drive_id"):
                    params["corpora"] = "drive"
                if token:
                    params["pageToken"] = token
                r = d.get("files", **params)
                r.raise_for_status()
                body = r.json()
                for f in body.get("files", []):
                    yield from emit(f)
                token = body.get("nextPageToken")
                if not token:
                    mode, token, done = "changes", start_token, True
                    break
            else:
                params = {**d.list_params(), "pageSize": page_size, "pageToken": token,
                          "fields": f"nextPageToken,newStartPageToken,changes(fileId,removed,file({FILE_FIELDS}))"}
                r = d.get("changes", **params)
                r.raise_for_status()
                body = r.json()
                for ch in body.get("changes", []):
                    f = ch.get("file")
                    if ch.get("removed") or not f or f.get("trashed"):
                        yield {"type": "delete", "source_id": ch["fileId"]}
                    else:
                        yield from emit(f)
                if body.get("nextPageToken"):
                    token = body["nextPageToken"]
                else:
                    token, done = body["newStartPageToken"], True
                    break
            if stats["fetched"] + page_size > max_records or stats["listed"] >= LIST_CAP:
                break
        stats["downloaded"] = d.downloads
    yield {"type": "checkpoint", "done": done, "stats": stats,
           "checkpoint": {"mode": mode, "page_token": token, "start_token": start_token}}


def verify(payload: dict) -> Iterator[dict]:
    """Impersonate the user and fetch the file: 403/404 => denied. With OAuth (no service account) there is no way
    to act as another user, so the answer is `unsupported` and the caller keeps the permissions captured at read."""
    if uses_oauth(payload["config"]) or not payload["config"].get("service_account_json"):
        yield {"type": "verify", "outcome": "unsupported", "content_hash": None}
        return
    with http_client() as c:
        d = Drive(c, payload["config"], subject=payload["user_email"])
        r = d.get(f"files/{payload['source_id']}", supportsAllDrives="true",
                  fields="id,trashed,modifiedTime,md5Checksum,version")
        if r.status_code in (403, 404):
            yield {"type": "verify", "outcome": "denied", "content_hash": None}
            return
        r.raise_for_status()
        f = r.json()
        if f.get("trashed"):
            yield {"type": "verify", "outcome": "missing", "content_hash": None}
            return
        h = hashlib.sha256(f"{f.get('md5Checksum') or ''}|{f.get('modifiedTime')}|{f.get('version')}".encode()).hexdigest()
        exp = payload.get("content_hash")
        yield {"type": "verify", "outcome": "changed" if exp and exp != h else "ok", "content_hash": h}


HANDLERS = {"spec": spec, "check": check, "diagnose": diagnose, "read": read, "verify": verify}
