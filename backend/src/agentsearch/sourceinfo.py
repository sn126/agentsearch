"""Human-readable source labels for citations and results.

Documents are identified internally as `<connector-uuid>:<path>`, and `document.uri` can be a server path
(`file:///...`). Neither belongs in a browser: callers get the document title, the connector's name and kind, and
an external link only when it is a real web URL (Google Drive's `webViewLink`).
"""
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlparse

from psycopg import AsyncConnection

KIND_LABELS = {"gdrive": "Drive", "files": "Files", "sharepoint": "SharePoint", "smb": "File share"}


def web_url(uri: str | None) -> str | None:
    """The uri if it is a plain http(s) URL, else None (file paths and other schemes are never exposed)."""
    if not uri:
        return None
    u = urlparse(uri.strip())
    return uri.strip() if u.scheme in ("http", "https") and u.netloc else None


def label(kind: str | None, title: str | None, doc_id: str = "") -> str:
    k = KIND_LABELS.get(kind or "", (kind or "").capitalize())
    t = (title or "").strip() or (doc_id.split(":", 1)[-1].rsplit("/", 1)[-1] if doc_id else "Untitled document")
    return f"{k} · {t}" if k else t


async def doc_labels(conn: AsyncConnection, doc_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
    """doc_id -> {title, source_name, source_kind, label, external_url}. Call only for documents the reader may see."""
    ids = list(dict.fromkeys(doc_ids))
    if not ids:
        return {}
    rows = await (await conn.execute(
        "SELECT d.id, d.title, d.uri, c.name AS connector_name, c.kind AS connector_kind FROM document d "
        "JOIN connector c ON c.id = d.connector_id WHERE d.id = ANY(%s)", (ids,))).fetchall()
    return {r["id"]: {"title": r["title"] or None, "source_name": r["connector_name"],
                      "source_kind": r["connector_kind"], "label": label(r["connector_kind"], r["title"], r["id"]),
                      "external_url": web_url(r["uri"]) if r["connector_kind"] != "files" else None}
            for r in rows}


async def enrich_basis(conn: AsyncConnection, basis: dict[str, Any] | None) -> dict[str, Any] | None:
    """Add labels to every non-redacted citation (in place) and return the basis. Redacted citations get none."""
    if not basis:
        return basis
    docs = [c["doc_id"] for fb in basis.values() for c in fb.get("citations") or [] if not c.get("redacted")]
    info = await doc_labels(conn, docs)
    for fb in basis.values():
        for c in fb.get("citations") or []:
            if not c.get("redacted") and c["doc_id"] in info:
                c.update(info[c["doc_id"]])
    return basis
