"""Local directory connector."""
import hashlib
import json
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path

from agentsearch_connectors import extract

EXTS = {".md": "text/markdown", ".txt": "text/plain", ".html": "text/html", ".json": "application/json",
        ".csv": "text/csv", **extract.EXTS}
ACL_FILE = ".acl.json"
DEFAULT_ACL = ["public"]
# `.acl.json` is {"principals": [...allow], "deny": [...]}; deny wins over allow. Internally a folder's ACL is one
# sorted list with deny entries prefixed DENY (so the ACL hash of a folder without deny is unchanged); records
# carry `acl` (allow) and `acl_deny`.
DENY = "!"


def split_acl(acl: list[str]) -> tuple[list[str], list[str]]:
    deny = sorted(x[len(DENY):] for x in acl if x.startswith(DENY))
    return sorted(x for x in acl if not x.startswith(DENY) and x not in deny), deny

CONFIG_SCHEMA = {
    "type": "object",
    "required": ["root"],
    "properties": {"root": {"type": "string", "description": "absolute directory to index"}},
}
MANIFEST = {
    "kind": "files", "title": "Folder on the server",
    "summary": "Markdown, text, HTML, JSON, CSV, PDF, Word, Excel and PowerPoint files in a folder the operator "
               "has approved.",
    "methods": [
        {"id": "path", "label": "Folder path", "recommended": True,
         "description": "Index a folder on the server. Permissions come from .acl.json files in the folder tree.",
         "coverage": "Files in the folder and its subfolders",
         "fields": [
             {"key": "root", "label": "Folder", "type": "text", "required": True,
              "placeholder": "/srv/agentsearch/sources/<workspace>",
              "help": "An absolute path under your workspace folder or a folder your operator approved.",
              "how_to_get": {"summary": "Put the files in your workspace folder on the server, or ask your operator "
                                        "to approve another folder.",
                             "steps": [{"text": "Copy the files into the workspace folder shown on the Connectors "
                                                "page (its default folder), or ask the operator to add your folder to "
                                                "the workspace's approved roots."}]}}],
         "checks": [{"id": "root", "label": "Folder exists and can be read"}]},
    ],
    "checks": [{"id": "root", "label": "Folder exists and can be read"}],
}


class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.skip = 0
        self.title = ""
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.skip += 1
        if tag == "title":
            self._in_title = True

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self.skip:
            self.skip -= 1
        if tag == "title":
            self._in_title = False
        if tag in ("p", "div", "br", "li", "h1", "h2", "h3", "tr"):
            self.parts.append("\n")

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif not self.skip:
            self.parts.append(data)


def html_to_text(html: str) -> tuple[str, str]:
    p = _Text()
    p.feed(html)
    text = re.sub(r"\n\s*\n+", "\n\n", "".join(p.parts)).strip()
    return text, p.title.strip()


def _root(config: dict) -> Path:
    try:
        root = Path(config["root"]).resolve(strict=True)
    except (OSError, RuntimeError):
        raise ValueError(f"root is not a directory: {config['root']}") from None
    if not root.is_dir():
        raise ValueError(f"root is not a directory: {root}")
    return root


def _acl_for(path: Path, root: Path, cache: dict[Path, list[str]]) -> list[str]:
    d = path.parent
    chain: list[Path] = []
    while True:
        if d in cache:
            res = cache[d]
            break
        chain.append(d)
        f = d / ACL_FILE
        if f.is_file():
            try:
                spec_ = json.loads(f.read_text())
                deny = {DENY + str(x) for x in spec_.get("deny", []) or []}
                res = sorted(set(spec_.get("principals", [])) | deny)
            except (ValueError, AttributeError, TypeError):
                res = []  # malformed ACL file: fail closed
            cache[d] = res
            chain.pop()
            break
        if d == root or root not in d.parents:
            res = DEFAULT_ACL
            break
        d = d.parent
    for c in chain:
        cache[c] = res
    return res


def scan(root: Path) -> dict[str, tuple[Path, int, list[str]]]:
    """source_id -> (path, mtime_ns, acl) for every text-like file under root."""
    out: dict[str, tuple[Path, int, list[str]]] = {}
    cache: dict[Path, list[str]] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root)
        if any(part.startswith(".") for part in rel.parts) or not p.is_file() or p.suffix.lower() not in EXTS:
            continue
        if p.is_symlink() or p.parent != root:
            try:
                real = p.resolve(strict=True)
            except (OSError, RuntimeError):
                continue
            if real != root and root not in real.parents:
                continue  # a symlink (file or directory) that points outside the root
        out[rel.as_posix()] = (p, p.stat().st_mtime_ns, _acl_for(p, root, cache))
    return out


def _acl_hash(acl: list[str]) -> str:
    return hashlib.sha256("\n".join(sorted(acl)).encode()).hexdigest()[:16]


def _load(path: Path) -> tuple[str, str]:
    """(text, title); raises extract.Skip for a binary document that cannot be indexed."""
    kind = extract.kind_for(EXTS[path.suffix.lower()])
    if kind:
        size = path.stat().st_size
        if size > extract.MAX_BYTES:
            raise extract.Skip("too_large", f"{size // (1024 * 1024)} MB (limit {extract.MAX_BYTES // (1024 * 1024)} MB)")
        return extract.extract(kind, path.read_bytes()), path.stem
    raw = path.read_text(errors="replace")
    title = ""
    if path.suffix.lower() == ".html":
        raw, title = html_to_text(raw)
    elif path.suffix.lower() == ".md":
        m = re.search(r"^#\s+(.+)$", raw, re.M)
        title = m.group(1).strip() if m else ""
    return raw, title or path.stem


def spec(_: dict) -> Iterator[dict]:
    yield {"type": "spec", "config_schema": CONFIG_SCHEMA, "manifest": MANIFEST}


def diagnose(payload: dict) -> Iterator[dict]:
    label = MANIFEST["checks"][0]["label"]
    try:
        root = _root(payload.get("config") or {})
        yield {"type": "diagnostic", "id": "root", "label": label, "status": "ok",
               "message": f"{len(scan(root))} files"}
    except Exception as e:
        msg = str(e) if isinstance(e, ValueError) else f"{type(e).__name__}: {e}"
        yield {"type": "diagnostic", "id": "root", "label": label, "status": "fail", "message": msg}


def check(payload: dict) -> Iterator[dict]:
    diags = list(diagnose(payload))
    bad = next((d for d in diags if d["status"] not in ("ok", "skipped")), None)
    yield {"type": "check", "ok": bad is None, "message": bad["message"] if bad else diags[0]["message"]}


def read(payload: dict) -> Iterator[dict]:
    """Checkpoint: {mtime_ns, seen, acls, cursor}. `mtime_ns`/`seen` are committed when a sync completes;
    `cursor` (last emitted source_id) paginates within a sync; `acls` detects ACL-only changes."""
    root = _root(payload.get("config") or {})
    cp = payload.get("checkpoint") or {}
    max_records = int(payload.get("max_records") or 200)
    committed = int(cp.get("mtime_ns", 0))
    prev_seen = set(cp.get("seen", []))
    acls: dict[str, str] = dict(cp.get("acls", {}))
    cursor = cp.get("cursor")
    files = scan(root)

    pending = [
        sid for sid in sorted(files)
        if (cursor is None or sid > cursor)
        and (files[sid][1] > committed or acls.get(sid) != _acl_hash(files[sid][2]))
    ]
    batch, rest = pending[:max_records], pending[max_records:]
    for sid in batch:
        path, mtime_ns, acl = files[sid]
        acls[sid] = _acl_hash(acl)
        try:
            text, title = _load(path)
        except extract.Skip as e:
            yield {"type": "skip", "source_id": sid, "title": path.name, "uri": path.as_uri(),
                   "content_type": EXTS[path.suffix.lower()], "reason": e.reason, "detail": e.detail[:200]}
            continue
        allow, deny = split_acl(acl)
        doc = {"source_id": sid, "title": title, "uri": path.as_uri(), "text": text,
               "source_updated_at": datetime.fromtimestamp(mtime_ns / 1e9, UTC).isoformat(),
               "acl": allow, "content_type": EXTS[path.suffix.lower()]}
        if deny:
            doc["acl_deny"] = deny
        yield {"type": "record", "doc": doc}
    if rest:
        yield {"type": "checkpoint", "done": False,
               "checkpoint": {"mtime_ns": committed, "seen": sorted(prev_seen), "acls": acls, "cursor": batch[-1]}}
        return
    for gone in sorted(prev_seen - set(files)):
        acls.pop(gone, None)
        yield {"type": "delete", "source_id": gone}
    acls = {k: v for k, v in acls.items() if k in files}
    top = max([committed] + [m for _, m, _ in files.values()])
    yield {"type": "checkpoint", "done": True,
           "checkpoint": {"mtime_ns": top, "seen": sorted(files), "acls": acls, "cursor": None}}


def verify(payload: dict) -> Iterator[dict]:
    root = _root(payload.get("config") or {})
    sid = payload["source_id"]
    email = payload.get("user_email", "")
    f = scan(root).get(sid)
    if f is None:
        yield {"type": "verify", "outcome": "missing", "content_hash": None}
        return
    path, _, raw_acl = f
    acl, deny = split_acl(raw_acl)
    try:
        text, _ = _load(path)
    except extract.Skip:
        yield {"type": "verify", "outcome": "missing", "content_hash": None}
        return
    h = hashlib.sha256(text.encode()).hexdigest()
    expected = payload.get("content_hash")
    if f"user:{email}" in deny:
        outcome = "denied"
    elif deny and any(not p.startswith("user:") for p in deny):
        outcome = "unsupported"  # a group/domain deny may apply: membership is not known here; Postgres decides
    elif "public" in acl or f"user:{email}" in acl:
        outcome = "changed" if expected and expected != h else "ok"
    elif any(p.startswith("group:") for p in acl):
        outcome = "unsupported"  # group membership is not known to the connector; Postgres decides
    else:
        outcome = "denied"
    yield {"type": "verify", "outcome": outcome, "content_hash": h}


HANDLERS = {"spec": spec, "check": check, "diagnose": diagnose, "read": read, "verify": verify}
