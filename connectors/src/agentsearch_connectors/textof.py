"""Bytes of a named file -> (text, title), shared by the SharePoint and SMB connectors. Raises extract.Skip."""
import re

from agentsearch_connectors import extract

TEXT_EXTS = {".md": "text/markdown", ".txt": "text/plain", ".html": "text/html", ".htm": "text/html",
             ".json": "application/json", ".csv": "text/csv", ".log": "text/plain", ".xml": "text/xml"}


def mime_for(name: str, mime: str | None = None) -> str:
    if mime and mime != "application/octet-stream":
        return mime
    m = re.search(r"\.[A-Za-z0-9]+$", name or "")
    ext = m.group(0).lower() if m else ""
    return TEXT_EXTS.get(ext) or extract.EXTS.get(ext) or "application/octet-stream"


def stem(name: str) -> str:
    return re.sub(r"\.[A-Za-z0-9]+$", "", name or "") or name


def precheck(name: str, mime: str, size: int) -> str | None:
    """Decide before any download: -> extractor kind (None for plain text). Raises Skip for unsupported types and
    files over the size cap."""
    kind = extract.kind_for(mime, name)
    if kind is None and not (mime.startswith("text/") or mime in ("application/json", "text/xml")):
        raise extract.Skip("unsupported", mime or "unknown type")
    if kind == "pdf" and not extract.pdf_available():
        raise extract.Skip("unsupported", "PDF support is not installed")
    if size > extract.MAX_BYTES:
        raise extract.Skip("too_large", f"{size // (1024 * 1024)} MB (limit {extract.MAX_BYTES // (1024 * 1024)} MB)")
    return kind


def text_of(name: str, mime: str, data: bytes, kind: str | None) -> tuple[str, str]:
    if kind:
        return extract.extract(kind, data), stem(name)
    raw = data.decode("utf-8", errors="replace")[:extract.MAX_CHARS]
    title = ""
    if mime == "text/html":
        from agentsearch_connectors.files import html_to_text
        raw, title = html_to_text(raw)
    elif mime == "text/markdown":
        m = re.search(r"^#\s+(.+)$", raw, re.M)
        title = m.group(1).strip() if m else ""
    if not raw.strip():
        raise extract.Skip("no_text", "empty")
    return raw, title or stem(name)
