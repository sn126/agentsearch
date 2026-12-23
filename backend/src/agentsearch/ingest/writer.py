"""Document writer: version test, text (document_version), chunks, ACL, deletes. One transaction per document."""
import asyncio
import hashlib
import json
from datetime import datetime
from typing import Any
from uuid import UUID

from agentsearch import db, objstore, tei
from agentsearch.config import settings
from agentsearch.ingest.chunker import chunk_text
from agentsearch.lifecycle import pipeline, retention

EMBED_BATCH = 32


def doc_id_for(connector_id: str | UUID, source_id: str) -> str:
    return f"{connector_id}:{source_id}"


def content_hash(text: str, acl: list[str], title: str, deny: list[str] | None = None) -> str:
    """New-version test: sha256 over text, sorted ACL and title, plus the sorted deny list when
    there is one (so documents without deny entries keep the hash they had before deny existed)."""
    h = hashlib.sha256()
    parts = [text, "\n".join(sorted(set(acl))), title]
    if deny:
        parts.append("deny\n" + "\n".join(sorted(set(deny))))
    for part in parts:
        h.update(part.encode())
        h.update(b"\x00")
    return h.hexdigest()


def _ts(v: Any) -> datetime | None:
    if not v:
        return None
    if isinstance(v, datetime):
        return v
    return datetime.fromisoformat(str(v).replace("Z", "+00:00"))


async def upsert_document(tenant_id: str | UUID, connector_id: str | UUID, doc: dict) -> str:
    """Returns "new", "updated", "skipped" or "erased" (an erasure tombstone dropped the record: lifecycle/
    pipeline.py)."""
    did = doc_id_for(connector_id, doc["source_id"])
    text, title = doc.get("text") or "", doc.get("title") or ""
    deny = sorted(set(doc.get("acl_deny") or []))  # deny entries win over allow (acl_set)
    acl = sorted(set(doc.get("acl") or []) - set(deny))
    chash = content_hash(text, acl, title, deny)

    rev = doc.get("revision")
    async with db.tenant_conn(tenant_id) as conn:
        row = await (await conn.execute(
            "SELECT content_hash, deleted, source_revision FROM document WHERE id = %s", (did,))).fetchone()
        if row and not row["deleted"] and row["content_hash"] == chash:
            if rev and row["source_revision"] != rev:  # same content at a new source revision: remember it
                await conn.execute("UPDATE document SET source_revision = %s WHERE id = %s", (rev, did))
            return "skipped"
        if await pipeline.tombstone_blocks(conn, tenant_id, connector_id, doc["source_id"], chash, mutate=False):
            return "erased"

    # Embed outside the write transaction; the connector sync is single-flight per connector.
    pieces = chunk_text(text) or ([title] if title.strip() else [])
    vectors: list[list[float]] = []
    for i in range(0, len(pieces), EMBED_BATCH):
        vectors.extend(await tei.embed(pieces[i : i + EMBED_BATCH], batch=EMBED_BATCH))

    async with db.tenant_conn(tenant_id) as conn:
        cur = await (await conn.execute(
            "SELECT version, content_hash, deleted FROM document WHERE id = %s FOR UPDATE", (did,))).fetchone()
        if cur and not cur["deleted"] and cur["content_hash"] == chash:
            return "skipped"
        if await pipeline.tombstone_blocks(conn, tenant_id, connector_id, doc["source_id"], chash):
            return "erased"
        version = (cur["version"] + 1) if cur else 1
        # The text lives in document_version.text (migration 0038). The object-store copy is the legacy raw copy,
        # written only while AS_DOC_TEXT_BLOBS is on (off by default).
        raw_ref = f"docs/{tenant_id}/{did}/{version}.txt" if settings().doc_text_blobs else None
        if raw_ref:
            await asyncio.to_thread(objstore.put_text, raw_ref, text)
        params = (title, doc.get("uri"), version, chash, _ts(doc.get("source_updated_at")), raw_ref, rev)
        if cur is None:
            await conn.execute(
                """INSERT INTO document (tenant_id, id, connector_id, source_id, title, uri, version, content_hash,
                   source_updated_at, raw_ref, source_revision) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (tenant_id, did, str(connector_id), doc["source_id"], *params))
        else:
            await conn.execute(
                """UPDATE document SET title=%s, uri=%s, version=%s, content_hash=%s, source_updated_at=%s,
                   raw_ref=%s, source_revision=%s, deleted=false, updated_at=now() WHERE id=%s""", (*params, did))
        await conn.execute(
            "INSERT INTO document_version (tenant_id, doc_id, version, content_hash, raw_ref, text) "
            "VALUES (%s, %s, %s, %s, %s, %s)", (tenant_id, did, version, chash, raw_ref, text))
        await conn.execute("DELETE FROM chunk WHERE doc_id = %s", (did,))
        for ordinal, (piece, vec) in enumerate(zip(pieces, vectors)):
            await conn.execute(
                """INSERT INTO chunk (tenant_id, doc_id, doc_version, ordinal, chunk_id, text, embedding)
                   VALUES (%s, %s, %s, %s, %s, %s, %s::real[])""",
                (tenant_id, did, version, ordinal, f"{did}#{version}#{ordinal}", piece, vec))
        await _replace_acl(conn, tenant_id, did, acl, deny)
        # fact layer: classify + extract this version on the task queue (carries facts forward when
        # only the ACL or title changed)
        from agentsearch.facts.tasks import enqueue_extract
        await enqueue_extract(conn, tenant_id, did, version)
    return "updated" if cur else "new"


async def _replace_acl(conn, tenant_id, did: str, acl: list[str], deny: list[str] | None = None) -> None:
    """Replace document_acl (the raw ACL), touching only changed rows (each row change fires an outbox trigger).
    The document's acl_set is derived from these rows at commit (trigger, migration 0031)."""
    rows = await (await conn.execute(
        "SELECT principal, effect FROM document_acl WHERE doc_id = %s", (did,))).fetchall()
    have = {(r["principal"], r["effect"]) for r in rows}
    want = {(p, "allow") for p in acl} | {(p, "deny") for p in deny or []}
    gone = sorted({p for p, _ in have - want})
    if gone:
        await conn.execute("DELETE FROM document_acl WHERE doc_id = %s AND principal = ANY(%s)", (did, gone))
    for p, effect in sorted(want - have):
        await conn.execute("INSERT INTO document_acl (tenant_id, doc_id, principal, effect) VALUES (%s, %s, %s, %s)",
                           (tenant_id, did, p, effect))


async def update_acl(tenant_id: str | UUID, connector_id: str | UUID, rec: dict) -> str:
    """A permission-only change the connector decided without downloading (record type `acl`): replace the raw
    ACL rows, keep text, chunks and version. The content hash is recomputed from the stored text so a later full
    record of the same content is still recognised as unchanged. Returns "updated", "skipped" or "missing"."""
    did = doc_id_for(connector_id, rec["source_id"])
    deny = sorted(set(rec.get("acl_deny") or []))
    acl = sorted(set(rec.get("acl") or []) - set(deny))
    async with db.tenant_conn(tenant_id) as conn:
        row = await (await conn.execute(
            """SELECT d.title, d.content_hash, d.deleted, v.text FROM document d
                 LEFT JOIN document_version v ON v.doc_id = d.id AND v.version = d.version
                WHERE d.id = %s FOR UPDATE OF d""", (did,))).fetchone()
        if row is None or row["deleted"]:
            return "missing"
        chash = content_hash(row["text"], acl, row["title"] or "", deny) if row["text"] is not None \
            else row["content_hash"]
        rows = await (await conn.execute(
            "SELECT principal, effect FROM document_acl WHERE doc_id = %s", (did,))).fetchall()
        same = {(r["principal"], r["effect"]) for r in rows} == \
            {(p, "allow") for p in acl} | {(p, "deny") for p in deny}
        await _replace_acl(conn, tenant_id, did, acl, deny)
        await conn.execute("UPDATE document SET content_hash = %s, source_revision = %s, updated_at = now() "
                           "WHERE id = %s", (chash, rec.get("revision"), did))
    return "skipped" if same else "updated"


async def delete_document(tenant_id: str | UUID, connector_id: str | UUID, source_id: str) -> bool:
    """The source deleted the item: phase 1 of a `source_deleted` erasure (deleted, ACL rows dropped: invisible at
    once), whose purge runs after the policy's grace (lifecycle/retention.py). Under a legal hold the document is
    only marked deleted; the retention pass files the erasure when the hold is lifted. Returns False if absent or
    already deleted."""
    did = doc_id_for(connector_id, source_id)
    async with db.tenant_conn(tenant_id) as conn:
        cur = await (await conn.execute(
            "SELECT deleted FROM document WHERE id = %s FOR UPDATE", (did,))).fetchone()
        if cur is None or cur["deleted"]:
            return False
        grace = await retention.grace_hours(conn, tenant_id, connector_id)
        if grace is None:
            await conn.execute("UPDATE document SET deleted=true, updated_at=now() WHERE id=%s", (did,))
            await conn.execute("DELETE FROM document_acl WHERE doc_id = %s", (did,))
        else:
            await pipeline.file_document(conn, tenant_id, did, "source_deleted", delay_h=grace)
    return True


SKIP_FIELDS = ("source_id", "title", "reason", "detail", "uri", "content_type")
# Connector skip reasons that are a property of the file at that revision (not transient): remembered in
# connector_skip so an unchanged skipped file is not downloaded again.
STICKY_SKIPS = ("unsupported", "too_large", "export_refused", "unreadable", "no_text", "extract_failed")


async def known_revisions(tenant_id: str | UUID, connector_id: str | UUID) -> dict:
    """Change-detection manifest for the connector: {"revisions": {source_id: revision}, "skips": {source_id:
    skip fields}}. Live documents with a stored revision plus files skipped at a known revision."""
    async with db.tenant_conn(tenant_id) as conn:
        docs = await (await conn.execute(
            "SELECT source_id, source_revision FROM document WHERE connector_id = %s AND NOT deleted "
            "AND source_revision IS NOT NULL", (str(connector_id),))).fetchall()
        skips = await (await conn.execute(
            "SELECT source_id, revision, reason, detail, title, uri, content_type FROM connector_skip "
            "WHERE connector_id = %s", (str(connector_id),))).fetchall()
    revisions = {r["source_id"]: r["source_revision"] for r in docs}
    skip_map = {}
    for r in skips:
        revisions.setdefault(r["source_id"], r["revision"])
        if revisions[r["source_id"]] == r["revision"]:
            skip_map[r["source_id"]] = {k: r[k] for k in SKIP_FIELDS if k != "source_id"}
    return {"revisions": revisions, "skips": skip_map}


async def _note_skip(tenant_id, connector_id, rec: dict) -> None:
    async with db.tenant_conn(tenant_id) as conn:
        if rec.get("revision") and rec.get("reason") in STICKY_SKIPS:
            await conn.execute(
                """INSERT INTO connector_skip (tenant_id, connector_id, source_id, revision, reason, detail, title,
                   uri, content_type) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (tenant_id, connector_id, source_id) DO UPDATE SET revision = EXCLUDED.revision,
                   reason = EXCLUDED.reason, detail = EXCLUDED.detail, title = EXCLUDED.title, uri = EXCLUDED.uri,
                   content_type = EXCLUDED.content_type, updated_at = now()""",
                (str(tenant_id), str(connector_id), rec["source_id"], rec["revision"], rec["reason"],
                 rec.get("detail"), rec.get("title"), rec.get("uri"), rec.get("content_type")))
        else:
            await _forget_skip(conn, connector_id, rec["source_id"])


async def _forget_skip(conn, connector_id, source_id: str) -> None:
    await conn.execute("DELETE FROM connector_skip WHERE connector_id = %s AND source_id = %s",
                       (str(connector_id), source_id))


def read_batch(batch_ref: str) -> list[dict]:
    # split on "\n" only: splitlines() would also break inside text holding U+2028, U+0085 or \x1c-\x1e
    return [json.loads(line) for line in objstore.get_text(batch_ref).split("\n") if line.strip()]


DOC_ATTEMPTS = 2  # a failing document is retried once in place before it is reported


async def process_records(tenant_id: str | UUID, connector_id: str | UUID, records: list[dict]) -> dict:
    """Apply connector records. Per-document failures are collected, not raised (see connector_sync.settle).
    `skipped` counts records whose content was unchanged (including `unchanged` records the connector decided
    before download); `skips` lists files the connector could not index."""
    res: dict[str, Any] = {"upserted": 0, "skipped": 0, "deleted": 0, "errors": [], "skips": [], "erased": [],
                           "acl_updated": 0, "principals": 0}
    for rec in records:
        for attempt in range(DOC_ATTEMPTS):
            try:
                await _apply(tenant_id, connector_id, rec, res)
                break
            except Exception as e:
                if attempt + 1 < DOC_ATTEMPTS:
                    await asyncio.sleep(0.5)
                    continue
                doc = rec.get("doc") or {}
                sid = rec.get("source_id") or doc.get("source_id")
                res["errors"].append({"source_id": sid, "title": doc.get("title"),
                                      "error": f"{type(e).__name__}: {e}"[:300]})
    res.pop("_kind", None)
    return res


async def _apply(tenant_id, connector_id, rec: dict, res: dict) -> None:
    t = rec["type"]
    if t == "unchanged":  # the connector saw the same revision and did not download the file
        res["skipped"] += 1
    elif t == "skip":  # a file the connector could not index (reason code from the connector)
        async with db.tenant_conn(tenant_id) as conn:
            if await pipeline.tombstone_blocks(conn, tenant_id, connector_id, rec["source_id"], None, mutate=False):
                res["skipped"] += 1  # an erased item: its title and path are not recorded again
                res["erased"].append(rec["source_id"])
                return
        await _note_skip(tenant_id, connector_id, rec)
        res["skips"].append({k: rec.get(k) for k in SKIP_FIELDS})
    elif t == "record":
        r = await upsert_document(tenant_id, connector_id, rec["doc"])
        res["upserted" if r in ("new", "updated") else "skipped"] += 1
        if r == "erased":
            res["erased"].append(rec["doc"]["source_id"])
        if rec["doc"].get("revision"):
            async with db.tenant_conn(tenant_id) as conn:
                await _forget_skip(conn, connector_id, rec["doc"]["source_id"])
    elif t == "acl":  # permissions changed, content did not: no download, no re-embedding
        r = await update_acl(tenant_id, connector_id, rec)
        if r == "updated":
            res["acl_updated"] += 1
        else:
            res["skipped"] += 1
    elif t == "principal":  # a group the source expands itself, or a user alias (connectors.principals)
        from agentsearch.connectors import principals
        async with db.tenant_conn(tenant_id) as conn:
            kind = res.get("_kind")
            if kind is None:
                row = await (await conn.execute("SELECT kind FROM connector WHERE id = %s",
                                                (str(connector_id),))).fetchone()
                kind = res["_kind"] = row["kind"] if row else ""
            if await principals.apply(conn, tenant_id, connector_id, kind, rec) != "ignored":
                res["principals"] += 1
    elif t == "delete":
        async with db.tenant_conn(tenant_id) as conn:
            await _forget_skip(conn, connector_id, rec["source_id"])
        if await delete_document(tenant_id, connector_id, rec["source_id"]):
            res["deleted"] += 1
