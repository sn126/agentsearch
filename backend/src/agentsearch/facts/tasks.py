"""Extraction as tasks on the Postgres task queue (agentsearch/tasks).

  facts.extract  one document version: classify, extract, verify, store (queue `ingest`, below syncs in priority).
                 Enqueued by the writer in the transaction that creates the version, by `agentsearch facts
                 backfill` (missing or stale cards: schema or pipeline version bumps, extractor changes) and
                 idempotent per (document, version, pipeline key).
  facts.resolve  rebuild the tenant's entity_alias table after extractions (singleton per tenant, debounced).

A version whose text is unchanged (an ACL or title change makes a new version) carries its facts forward without
re-extracting. A model failure is retried by the task; on the last attempt, or when the budget is spent, the
document keeps its rules-tier facts and the card records the error (precision is unaffected; coverage shows it).
"""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from agentsearch import db
from agentsearch.config import settings
from agentsearch.tasks import queue
from agentsearch.tasks.worker import Kind, TaskContext

log = logging.getLogger("agentsearch.facts.tasks")
EXTRACT, RESOLVE = "facts.extract", "facts.resolve"
PRIORITY = -10  # syncs and other ingest work first
RESOLVE_DELAY_S = 5.0


def extractor_label() -> str:
    st = settings()
    label = "rules" + ("+gliner" if st.facts_gliner_model else "")
    if st.facts_llm:
        from agentsearch.facts.pipeline import llm_label
        from agentsearch.llm.routing import routing
        label = f"{llm_label(routing().choose('extract', st.facts_tier).model)}+{label}"
    return label


def current_pipeline() -> str:
    from agentsearch.facts.schemas import pipeline_key
    return pipeline_key(extractor_label())


async def enqueue_extract(conn, tenant_id: Any, doc_id: str, version: int, *, reason: str = "new",
                          pipeline: str | None = None) -> None:
    """In the caller's transaction (tenant connection). Idempotent per (doc, version, pipeline)."""
    if not settings().facts_enabled:
        return
    p = pipeline or current_pipeline()
    await queue.enqueue(conn, EXTRACT, {"doc_id": doc_id, "version": int(version), "reason": reason},
                        tenant_id=tenant_id, queue="ingest", priority=PRIORITY, max_attempts=3,
                        idempotency_key=f"facts:{tenant_id}:{_doc_key(doc_id)}:{version}:{p}")


def _doc_key(doc_id: str) -> str:
    """The document id hashed: an idempotency key must not carry an identifier erasure would have to scrub
    (lifecycle scrubs payloads, results and checkpoints, not keys)."""
    import hashlib
    return hashlib.sha256(doc_id.encode()).hexdigest()[:32]


async def _enqueue_resolve(tenant_id: str) -> None:
    async with db.tenant_conn(tenant_id) as conn:
        if await queue.active(conn, f"facts.resolve:{tenant_id}"):
            return
        try:
            await queue.enqueue(conn, RESOLVE, {}, tenant_id=tenant_id, queue="ingest", priority=PRIORITY,
                                singleton_key=f"facts.resolve:{tenant_id}",
                                run_after=await _db_now(conn) + timedelta(seconds=RESOLVE_DELAY_S))
        except queue.AlreadyActive:
            pass


async def _db_now(conn):
    return (await (await conn.execute("SELECT now() AS t")).fetchone())["t"]


async def _load(tenant_id: str, doc_id: str) -> dict[str, Any] | None:
    from agentsearch import doctext
    async with db.tenant_conn(tenant_id) as conn:
        row = await (await conn.execute("SELECT version, deleted, title, source_id FROM document WHERE id = %s",
                                        (doc_id,))).fetchone()
        if row is None:
            return None
        t = await doctext.texts(conn, [doc_id])
    return {**dict(row), "text": (t.get(doc_id) or {}).get("text") or ""}


async def self_names(conn, tenant_id: str, st: dict[str, Any]) -> list[str]:
    """The organisation's names for the prompt: configured, else the detected self cluster's names (verified
    domain label, else the most frequent party)."""
    from agentsearch.facts import resolve

    if st["self_names"]:
        return st["self_names"]
    rows = await (await conn.execute(
        "SELECT value_text AS n, count(DISTINCT doc_id) AS c FROM fact WHERE kind = 'party' AND verified "
        "GROUP BY value_text ORDER BY c DESC LIMIT 500")).fetchall()
    counts = {r["n"]: int(r["c"]) for r in rows}
    if not counts:
        return [s.capitalize() for s in resolve.domain_stems(st["domains"])][:1]
    total = await (await conn.execute(
        "SELECT count(DISTINCT doc_id) AS c FROM fact WHERE kind = 'party' AND verified")).fetchone()
    counts["__docs__"] = int(total["c"])
    cl = resolve.clusters([n for n in counts if n != "__docs__"])
    c = resolve.detect_self(cl, counts, None, st["domains"])
    names = sorted((n for n, k in cl.items() if k == c), key=lambda n: -counts.get(n, 0))
    return names[:3]


async def run_extract(ctx: TaskContext) -> dict[str, Any]:
    from agentsearch.facts import pipeline, store
    from agentsearch.facts.llm import GatewayLLM
    from agentsearch.llm.budget import BudgetExhausted

    tid, doc_id, version = ctx.tenant_id, ctx.payload["doc_id"], int(ctx.payload["version"])
    doc = await _load(tid, doc_id)
    if doc is None or doc["deleted"] or doc["version"] != version:
        return {"skipped": "document gone or newer version"}
    text = doc["text"] or ""
    thash = store.text_hash(text)
    pl = current_pipeline()
    async with db.tenant_conn(tid) as conn:
        card = await (await conn.execute("SELECT pipeline FROM doc_card WHERE doc_id = %s", (doc_id,))).fetchone()
        if card and card["pipeline"] == pl and await store.carry_forward(conn, doc_id, version, thash):
            return {"carried_forward": True}
        st = await store.settings_of(conn, tid)
        names = await self_names(conn, tid, st)
    st_ = settings()
    gl = None
    if st_.facts_gliner_model:
        from agentsearch.facts import gliner
        if gliner.available():
            gl = gliner.Gliner(st_.facts_gliner_model)
    inp = pipeline.DocInput(doc_id, version, doc["title"] or "", text, doc["source_id"] or "")
    error = None
    if st_.facts_llm:
        try:
            async with GatewayLLM(tid, st_.facts_tier, f"{ctx.id}:{ctx.attempt}") as llm:
                res = await pipeline.process(inp, llm=llm, gliner=gl, self_names=names, policy=st["policy"])
                usage = llm.usage
        except BudgetExhausted as e:
            error = f"budget exhausted: {e}"[:300]
            res, usage = None, None
        if res is not None and res.status == "failed" and ctx.attempt < ctx.max_attempts:
            raise RuntimeError(f"extraction failed: {res.error}")  # the task retries with backoff
        if res is None or res.status == "failed":  # degrade to the rules tier, recording why
            error = error or (res.error if res else None)
            res = await pipeline.process(inp, llm=None, gliner=gl, self_names=names, policy=st["policy"])
            res.extractor += " (model extraction failed)"
        if usage is not None:
            res.stats.update(llm_calls=usage.calls, input_tokens=usage.input_tokens,
                             output_tokens=usage.output_tokens, cost_usd=round(usage.cost_usd, 6))
    else:
        res = await pipeline.process(inp, llm=None, gliner=gl, self_names=names, policy=st["policy"])
    async with db.tenant_conn(tid) as conn:
        written = await store.save(conn, tid, doc_id, version, doc_type=res.doc_type,
                                   type_confidence=res.type_confidence, classifier=res.classifier, status=res.status,
                                   extractor=res.extractor, pipeline=pl, thash=thash, facts=res.facts,
                                   error=error or res.error, stats=res.stats)
    if written and any(f.field in ("party", "signature") or f.kind == "party" for f in res.facts):
        await _enqueue_resolve(tid)
    return {"doc_type": res.doc_type, "status": res.status, "facts": len(res.facts), "written": written}


async def _extract_failed(ctx: TaskContext, reason: str) -> None:
    from agentsearch.facts import store
    async with db.tenant_conn(ctx.tenant_id) as conn:
        await store.mark(conn, ctx.tenant_id, ctx.payload["doc_id"], int(ctx.payload["version"]), "failed",
                         f"task {reason}"[:300])


async def run_resolve(ctx: TaskContext) -> dict[str, Any]:
    from agentsearch.facts import store
    async with db.tenant_conn(ctx.tenant_id) as conn:
        n = await store.rebuild_aliases(conn, ctx.tenant_id)
    return {"names": n}


TASKS = [Kind(EXTRACT, run_extract, queue="ingest", on_failure=_extract_failed),
         Kind(RESOLVE, run_resolve, queue="ingest")]


# ---------------------------------------------------------------- backfill and status (CLI)

async def backfill(tenant: str | None = None, limit: int | None = None, dry_run: bool = False,
                   force: bool = False) -> dict[str, Any]:
    """Queue extraction for every live document whose card is missing, for an older version, failed, or made by
    another pipeline (schema/prompt/extractor change). force: every live document. Idempotent."""
    pl = current_pipeline()
    async with db.system_conn() as conn:
        rows = await (await conn.execute(
            """SELECT d.tenant_id, d.id, d.version, length(coalesce(v.text, '')) AS chars
                 FROM document d JOIN tenant t ON t.id = d.tenant_id
                 LEFT JOIN doc_card c ON c.tenant_id = d.tenant_id AND c.doc_id = d.id
                 LEFT JOIN document_version v ON v.doc_id = d.id AND v.version = d.version
                WHERE NOT d.deleted AND (%s::text IS NULL OR t.name = %s)
                  AND (%s OR c.doc_id IS NULL OR c.doc_version <> d.version OR c.status IN ('failed', 'pending')
                       OR c.pipeline IS DISTINCT FROM %s)
                ORDER BY d.tenant_id, d.id LIMIT %s""",
            (tenant, tenant, force, pl, limit or 10_000_000))).fetchall()
    out = {"pipeline": pl, "documents": len(rows), "chars": sum(int(r["chars"]) for r in rows),
           "llm": settings().facts_llm, "queued": 0}
    if settings().facts_llm:
        out["estimate"] = estimate(rows)
    if dry_run:
        return out
    by_tenant: dict[str, list] = {}
    for r in rows:
        by_tenant.setdefault(str(r["tenant_id"]), []).append(r)
    for tid, rs in by_tenant.items():
        async with db.tenant_conn(tid) as conn:
            for r in rs:
                await enqueue_extract(conn, tid, r["id"], r["version"], reason="backfill", pipeline=pl)
                out["queued"] += 1
    return out


def estimate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Upper-bound cost of model extraction for these documents: every document is assumed to reach the model
    (the rules classifier sends `other` documents nowhere, so the real figure is lower). Input = prompt overhead
    + text (chars/4, windowed at WINDOW_CHARS); output about 700 tokens."""
    from decimal import Decimal

    from agentsearch.facts.llm import WINDOW_CHARS
    from agentsearch.llm.routing import routing

    model = routing().choose("extract", settings().facts_tier).model
    spec = routing().spec(model)
    tin = sum(1200 + min(int(r["chars"]), WINDOW_CHARS) // 4 for r in rows)
    tout = 700 * len(rows)
    usd = None
    if spec is not None and spec.price is not None:
        usd = float((Decimal(tin) * spec.price.input + Decimal(tout) * spec.price.output) / Decimal(1_000_000))
    return {"model": model, "input_tokens": tin, "output_tokens": tout, "usd_upper_bound": usd}


async def status(tenant: str | None = None) -> list[dict[str, Any]]:
    async with db.system_conn() as conn:
        rows = await (await conn.execute(
            """SELECT t.name AS tenant, coalesce(c.doc_type, '(none)') AS doc_type,
                      coalesce(c.status, CASE WHEN c.doc_id IS NULL THEN 'missing' END) AS status,
                      count(*) AS documents,
                      count(*) FILTER (WHERE c.doc_version <> d.version) AS stale_version
                 FROM document d JOIN tenant t ON t.id = d.tenant_id
                 LEFT JOIN doc_card c ON c.tenant_id = d.tenant_id AND c.doc_id = d.id
                WHERE NOT d.deleted AND (%s::text IS NULL OR t.name = %s)
                GROUP BY 1, 2, 3 ORDER BY 1, 2, 3""", (tenant, tenant))).fetchall()
    return [dict(r) for r in rows]


async def set_settings(tenant: str, self_names: list[str] | None, policy: list[str] | None,
                       reset_policy: bool = False) -> dict[str, Any]:
    from agentsearch.facts.schemas import SCHEMAS
    if policy is not None:
        bad = [p for p in policy if p not in SCHEMAS]
        if bad:
            raise ValueError(f"unknown doc_types {bad}; known: {sorted(SCHEMAS)}")
    async with db.system_conn() as conn:
        t = await (await conn.execute("SELECT id FROM tenant WHERE name = %s", (tenant,))).fetchone()
        if t is None:
            raise LookupError(f"no tenant {tenant}")
        row = await (await conn.execute(
            """INSERT INTO fact_settings (tenant_id, self_names, policy) VALUES (%s, %s, %s)
               ON CONFLICT (tenant_id) DO UPDATE SET
                 self_names = COALESCE(%s, fact_settings.self_names),
                 policy = CASE WHEN %s THEN EXCLUDED.policy ELSE fact_settings.policy END, updated_at = now()
               RETURNING self_names, policy""",
            (t["id"], self_names or [], policy, self_names, policy is not None or reset_policy))).fetchone()
    return {"self_names": list(row["self_names"]), "policy": row["policy"]}
