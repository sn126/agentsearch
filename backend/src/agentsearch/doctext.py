"""Current-version document text: document_version.text (migration 0038), falling back to the object-store copy
for versions written before the text moved into Postgres and not yet backfilled (`agentsearch index backfill`)."""
import asyncio

from psycopg import AsyncConnection

from agentsearch import objstore


async def texts(conn: AsyncConnection, doc_ids: list[str]) -> dict[str, dict]:
    """doc_id -> {id, version, title, uri, source_updated_at, text} for existing documents whose current version's
    text is available. Run on a tenant connection after the readability check: it does not check ACLs."""
    if not doc_ids:
        return {}
    rows = await (await conn.execute(
        """SELECT d.id, d.version, d.title, d.uri, d.source_updated_at, d.raw_ref, v.text
             FROM document d LEFT JOIN document_version v
               ON v.tenant_id = d.tenant_id AND v.doc_id = d.id AND v.version = d.version
            WHERE d.id = ANY(%s)""", (list(doc_ids),))).fetchall()
    out: dict[str, dict] = {}
    for r in rows:
        text = r["text"]
        if text is None and r["raw_ref"]:
            try:
                text = await asyncio.to_thread(objstore.get_text, r["raw_ref"])
            except (FileNotFoundError, ValueError):
                text = None
        if text is not None:
            out[r["id"]] = {**{k: r[k] for k in ("id", "version", "title", "uri", "source_updated_at")}, "text": text}
    return out
