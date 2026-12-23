"""Directory sync as task `directory_sync` (queue `system`): one per tenant and directory source (singleton key
`directory:<tenant>:<source>`), scheduled through task_schedule like connector syncs.

Phases, each resumable from the task checkpoint {run_id, phase, cursor, group_i}:
  users -> groups -> members (every group, in id order) -> apply
Each fetched page is staged in directory_sync_stage (idempotent upsert) before the checkpoint moves past it, so a
worker killed mid-fetch resumes on another worker at the next unread page. `apply` reconciles the staged
snapshot into the identity graph in ONE transaction (identity.directory.apply_directory): only this source's
edges are touched (SCIM and local edges stay), users removed upstream are deactivated, identity_epoch is bumped
once. A crash before commit leaves the graph untouched and the next attempt re-applies; a crash after commit makes
the re-apply a no-op.

Configuration lives in directory_source (secrets sealed by connectors/secrets.py); `configure` also upserts the
schedule row `directory:<tenant>:<source>`, and the worker's startup hook reconciles schedule rows with the table.

Audit: configure / remove / start_sync write `directory_configured` / `directory_removed` /
`directory_sync_started` (actor: the operator, by default; they are CLI commands) in the same transaction as the
change, and every finished non-dry-run sync writes `directory_synced` (actor: system) with its status and stats.
"""
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from typing import Any

import httpx
from psycopg.types.json import Jsonb

from agentsearch import audit, db
from agentsearch.connectors import secrets
from agentsearch.crypto import envelope
from agentsearch.identity import directory
from agentsearch.identity.directory import DirGroup, DirMember, DirUser, auth
from agentsearch.tasks import cron as cronlib
from agentsearch.tasks import queue, schedules
from agentsearch.tasks.worker import Kind, Outcome

log = logging.getLogger("agentsearch.directory_sync")
QUEUE = "system"
DEFAULT_CRON = "0 */6 * * *"
SOURCES = ("google", "entra")
MAX_ATTEMPTS = 3
PERMANENT_HTTP = (400, 401, 403, 404)  # the directory refused our credentials or the request: retrying will not help


def singleton_key(tenant_id: Any, source: str) -> str:
    return f"directory:{tenant_id}:{source}"


def schedule_id_for(tenant_id: Any, source: str) -> str:
    return singleton_key(tenant_id, source)


@asynccontextmanager
async def _open_live(tenant_id: str, source: str, cfg: dict) -> AsyncIterator[directory.DirectorySource]:
    async with httpx.AsyncClient(timeout=60) as client:
        yield auth.build_source(source, cfg, client)


# Seam for tests and the worker harness: (tenant_id, source, plaintext config) -> async context manager
# yielding a DirectorySource. The default builds the live Google / Graph client.
OPEN_SOURCE = _open_live


# ---------------------------------------------------------------- configuration


class NotConfigured(LookupError):
    pass


async def configure(tenant_id: Any, source: str, config: dict | None = None, *, cron: str | None = None,
                    paused: bool | None = None, actor_kind: str = "operator") -> dict:
    """Create or update the tenant's directory source and its schedule. `config` (plaintext secrets) replaces the
    stored config when given; secrets are sealed. Raises auth.ConfigError, cronlib.CronError, SecretKeyMissing."""
    if source not in SOURCES:
        raise auth.ConfigError(f"unknown directory source {source!r} (expected entra or google)")
    if cron is not None:
        cron = cronlib.validate(cron)
    if config is not None:
        auth.check_config(source, config)
        config = await secrets.seal(tenant_id, config, auth.SECRET_KEYS)
    async with db.tenant_conn(tenant_id) as conn:
        cur = await (await conn.execute(
            "SELECT * FROM directory_source WHERE tenant_id = %s AND source = %s FOR UPDATE",
            (str(tenant_id), source))).fetchone()
        if cur is None and config is None:
            raise NotConfigured(f"no {source} directory configured for this workspace")
        row = await (await conn.execute(
            """INSERT INTO directory_source (tenant_id, source, config, schedule_cron, paused)
               VALUES (%s, %s, %s, COALESCE(%s, %s), COALESCE(%s, false))
               ON CONFLICT (tenant_id, source) DO UPDATE SET config = COALESCE(%s, directory_source.config),
                 schedule_cron = COALESCE(%s, directory_source.schedule_cron),
                 paused = COALESCE(%s, directory_source.paused), updated_at = now()
               RETURNING *""",
            (str(tenant_id), source, Jsonb(config or {}), cron, DEFAULT_CRON, paused,
             Jsonb(config) if config is not None else None, cron, paused))).fetchone()
        await _upsert_schedule(conn, row)
        await audit.record(conn, tenant_id, "directory_configured", actor_kind=actor_kind, target_type="directory",
                           target_id=source, details={"created": cur is None, "credentials_changed": config is not None,
                                                      "schedule_cron": row["schedule_cron"], "paused": row["paused"]})
    return row


async def _upsert_schedule(conn, row: dict) -> None:
    await schedules.upsert(conn, schedule_id_for(row["tenant_id"], row["source"]), "directory_sync",
                           row["schedule_cron"], {"tenant_id": str(row["tenant_id"]), "source": row["source"]},
                           tenant_id=row["tenant_id"], paused=row["paused"])


async def remove(tenant_id: Any, source: str, *, actor_kind: str = "operator") -> bool:
    """Delete the source's configuration and schedule (the identity graph is left as it is)."""
    async with db.tenant_conn(tenant_id) as conn:
        cur = await conn.execute("DELETE FROM directory_source WHERE tenant_id = %s AND source = %s",
                                 (str(tenant_id), source))
        await schedules.delete(conn, schedule_id_for(tenant_id, source))
        if cur.rowcount:
            await audit.record(conn, tenant_id, "directory_removed", actor_kind=actor_kind, target_type="directory",
                               target_id=source)
        return cur.rowcount > 0


async def reconcile_schedules() -> int:
    """Worker start: every directory_source has a matching schedule row (created if missing, updated if its cron
    or paused flag differs); schedule rows whose source is gone are removed. -> rows created, updated or removed."""
    n = 0
    async with db.system_conn() as conn:
        rows = await (await conn.execute(
            """SELECT d.*, s.cron AS s_cron, s.paused AS s_paused, s.id AS s_id FROM directory_source d
               LEFT JOIN task_schedule s ON s.id = 'directory:' || d.tenant_id::text || ':' || d.source""")).fetchall()
        for r in rows:
            if r["s_id"] is not None and r["s_cron"] == r["schedule_cron"] and r["s_paused"] == r["paused"]:
                continue
            try:
                await _upsert_schedule(conn, r)
                n += 1
            except Exception as e:
                log.warning("directory %s/%s: cannot schedule %r: %s", r["tenant_id"], r["source"],
                            r["schedule_cron"], e)
        cur = await conn.execute(
            """DELETE FROM task_schedule s WHERE s.kind = 'directory_sync' AND NOT EXISTS (
                 SELECT 1 FROM directory_source d WHERE s.id = 'directory:' || d.tenant_id::text || ':' || d.source)""")
        n += cur.rowcount
    if n:
        log.info("reconciled %d directory sync schedules", n)
    return n


# ---------------------------------------------------------------- running a sync


class SyncAlreadyRunning(RuntimeError):
    pass


async def start_sync(tenant_id: Any, source: str, *, dry_run: bool = False, actor_kind: str = "operator") -> str:
    """Enqueue a sync now. -> the task id. Raises NotConfigured, SyncAlreadyRunning."""
    async with db.tenant_conn(tenant_id) as conn:
        row = await (await conn.execute("SELECT 1 FROM directory_source WHERE tenant_id = %s AND source = %s",
                                        (str(tenant_id), source))).fetchone()
        if row is None:
            raise NotConfigured(f"no {source} directory configured for this workspace")
        try:
            t = await queue.enqueue(conn, "directory_sync",
                                    {"tenant_id": str(tenant_id), "source": source, "dry_run": dry_run},
                                    tenant_id=tenant_id, queue=QUEUE, singleton_key=singleton_key(tenant_id, source),
                                    max_attempts=MAX_ATTEMPTS)
        except queue.AlreadyActive as e:
            raise SyncAlreadyRunning(f"a {source} directory sync is already running") from e
        await audit.record(conn, tenant_id, "directory_sync_started", actor_kind=actor_kind, target_type="directory",
                           target_id=source, details={"task_id": str(t["id"]), "dry_run": dry_run})
    return str(t["id"])


async def dry_run_inline(tenant_id: Any, source: str) -> dict:
    """Pull and reconcile in this process, then roll back: the stats of what a sync would change. Staging and
    run history are not written."""
    cfg = await _plain_config(tenant_id, source)
    async with OPEN_SOURCE(str(tenant_id), source, cfg) as src:
        return await directory.sync_directory(tenant_id, src, dry_run=True)


async def _plain_config(tenant_id: Any, source: str) -> dict:
    async with db.tenant_conn(tenant_id) as conn:
        row = await (await conn.execute("SELECT config FROM directory_source WHERE tenant_id = %s AND source = %s",
                                        (str(tenant_id), source))).fetchone()
    if row is None:
        raise NotConfigured(f"no {source} directory configured for this workspace")
    return await secrets.unseal(tenant_id, row["config"] or {})


async def _run_row(task, tenant_id: str, source: str, dry_run: bool) -> str:
    async with db.tenant_conn(tenant_id) as conn:
        r = await (await conn.execute("SELECT id FROM directory_sync_run WHERE task_id = %s", (task.id,))).fetchone()
        if r is None:
            r = await (await conn.execute(
                "INSERT INTO directory_sync_run (tenant_id, source, task_id, dry_run) VALUES (%s, %s, %s, %s) "
                "RETURNING id", (tenant_id, source, task.id, dry_run))).fetchone()
    return str(r["id"])


async def _finish_run(tenant_id: str, run_id: str, status: str, stats: dict, errors: list[dict]) -> None:
    async with db.tenant_conn(tenant_id) as conn:
        r = await (await conn.execute("SELECT source, dry_run, finished_at FROM directory_sync_run WHERE id = %s "
                                      "FOR UPDATE", (run_id,))).fetchone()
        await conn.execute(
            "UPDATE directory_sync_run SET status = %s, stats = %s, errors = %s, finished_at = now() WHERE id = %s",
            (status, Jsonb(stats), Jsonb(errors), run_id))
        await conn.execute("DELETE FROM directory_sync_stage WHERE run_id = %s", (run_id,))
        if r is not None and r["finished_at"] is None and not r["dry_run"] and status in ("completed", "failed"):
            await audit.record(conn, tenant_id, "directory_synced", actor_kind="system", target_type="directory",
                               target_id=r["source"], details={"run_id": str(run_id), "status": status, "stats": stats,
                                                               "errors": len(errors)})


async def _stage(tenant_id: str, run_id: str, kind: str, items: list, group_ext: str = "") -> None:
    if not items:
        return
    async with db.tenant_conn(tenant_id) as conn:
        for it in items:
            await conn.execute(
                """INSERT INTO directory_sync_stage (run_id, tenant_id, kind, group_ext, ext_id, data)
                   VALUES (%s, %s, %s, %s, %s, %s)
                   ON CONFLICT (run_id, kind, group_ext, ext_id) DO UPDATE SET data = EXCLUDED.data""",
                (run_id, tenant_id, kind, group_ext, it.id, Jsonb(asdict(it))))


async def _staged(tenant_id: str, run_id: str) -> tuple[list[DirUser], list[DirGroup], dict[str, list[DirMember]]]:
    async with db.tenant_conn(tenant_id) as conn:
        rows = await (await conn.execute(
            "SELECT kind, group_ext, data FROM directory_sync_stage WHERE run_id = %s ORDER BY kind, group_ext, ext_id",
            (run_id,))).fetchall()
    users = [DirUser(**r["data"]) for r in rows if r["kind"] == "user"]
    groups = [DirGroup(**r["data"]) for r in rows if r["kind"] == "group"]
    members: dict[str, list[DirMember]] = {g.id: [] for g in groups}
    for r in rows:
        if r["kind"] == "member":
            members.setdefault(r["group_ext"], []).append(DirMember(**r["data"]))
    return users, groups, members


async def run_directory_sync(task) -> Outcome:
    p = task.payload
    tenant_id, source, dry_run = str(p["tenant_id"]), str(p["source"]), bool(p.get("dry_run"))
    cp = dict(task.checkpoint or {})
    run_id = await _run_row(task, tenant_id, source, dry_run)
    stats: dict[str, Any] = dict(cp.get("stats") or {})
    try:
        cfg = await _plain_config(tenant_id, source)
        async with OPEN_SOURCE(tenant_id, source, cfg) as src:
            if cp.get("phase") != "apply" and not await _fetch(task, src, tenant_id, run_id, cp, stats):
                await _finish_run(tenant_id, run_id, "cancelled", stats, [])
                return Outcome("cancelled", {"run_id": run_id, "stats": stats})
        users, groups, members = await _staged(tenant_id, run_id)
        res = await directory.apply_directory(tenant_id, source, users, groups, members, dry_run=dry_run)
        stats = {**res, "pages": stats.get("pages", 0)}
    except (NotConfigured, auth.ConfigError, secrets.SecretKeyMissing, envelope.SecretError) as e:  # not retryable
        await _finish_run(tenant_id, run_id, "failed", stats, [{"error": f"configuration: {e}"[:300]}])
        return Outcome("failed", error=f"configuration: {e}"[:300])
    except httpx.HTTPStatusError as e:
        if e.response.status_code in PERMANENT_HTTP:
            msg = f"the directory refused the request ({e.response.status_code} on {e.request.url.path})"
            await _finish_run(tenant_id, run_id, "failed", stats, [{"error": msg}])
            return Outcome("failed", error=msg)
        raise
    await _finish_run(tenant_id, run_id, "completed", stats, [])
    return Outcome("completed", {"run_id": run_id, "dry_run": dry_run, "stats": stats})


async def _fetch(task, src, tenant_id: str, run_id: str, cp: dict, stats: dict) -> bool:
    """Read every page not yet staged. -> False if a cancel was requested."""
    phase = cp.get("phase") or "users"

    async def save(**kw) -> None:
        cp.update(kw, run_id=run_id, stats=stats)
        await task.save(cp)

    for what in ("users", "groups"):
        if phase != what:
            continue
        cursor = cp.get("cursor")
        while True:
            if task.cancel_requested:
                return False
            page = await src.page(what, cursor)
            await _stage(tenant_id, run_id, what[:-1], page.items)
            stats["pages"] = stats.get("pages", 0) + 1
            cursor = page.next
            nxt = {"users": "groups", "groups": "members"}[what]
            await save(phase=what if cursor else nxt, cursor=cursor, group_i=0)
            if not cursor:
                phase = nxt
                break
    if phase == "members":
        async with db.tenant_conn(tenant_id) as conn:
            gs = await (await conn.execute(
                "SELECT data FROM directory_sync_stage WHERE run_id = %s AND kind = 'group' ORDER BY ext_id",
                (run_id,))).fetchall()
        groups = [DirGroup(**r["data"]) for r in gs]
        i, cursor = int(cp.get("group_i") or 0), cp.get("cursor")
        while i < len(groups):
            g = groups[i]
            if task.cancel_requested:
                return False
            page = await src.page("members", cursor, g)
            await _stage(tenant_id, run_id, "member", page.items, g.id)
            stats["pages"] = stats.get("pages", 0) + 1
            cursor = page.next
            if not cursor:
                i += 1
            await save(phase="members", cursor=cursor, group_i=i)
        await save(phase="apply", cursor=None, group_i=0)
    return True


async def _failed(task, reason: str) -> None:
    """Attempts exhausted: close the run as failed with the last error."""
    p = task.payload
    tenant_id = str(p["tenant_id"])
    async with db.tenant_conn(tenant_id) as conn:
        r = await (await conn.execute("SELECT id, stats FROM directory_sync_run WHERE task_id = %s",
                                      (task.id,))).fetchone()
    if r is not None:
        err = (task.row.get("error") or reason)[:300]
        await _finish_run(tenant_id, str(r["id"]), "failed", r["stats"] or {},
                          [{"error": f"{reason}: {err}"[:400]}])


# ---------------------------------------------------------------- status (admin API)


async def status(tenant_id: Any, runs_per_source: int = 5) -> list[dict]:
    """Per configured source: schedule and the last few runs, newest first. Secrets never appear."""
    out = []
    async with db.tenant_conn(tenant_id) as conn:
        srcs = await (await conn.execute(
            "SELECT source, schedule_cron, paused, created_at, updated_at FROM directory_source "
            "WHERE tenant_id = %s ORDER BY source", (str(tenant_id),))).fetchall()
        for s in srcs:
            sch = await schedules.get(conn, schedule_id_for(tenant_id, s["source"]))
            runs = await (await conn.execute(
                """SELECT id, task_id, dry_run, status, stats, errors, started_at, finished_at
                   FROM directory_sync_run WHERE tenant_id = %s AND source = %s
                   ORDER BY started_at DESC LIMIT %s""", (str(tenant_id), s["source"], runs_per_source))).fetchall()
            out.append({**s, "next_fire_at": None if sch is None or sch["paused"] else sch["next_fire_at"],
                        "last_fired_at": sch["last_fired_at"] if sch else None, "runs": runs})
    return out


TASKS = [Kind("directory_sync", run_directory_sync, queue=QUEUE, on_failure=_failed, max_attempts=MAX_ATTEMPTS,
              singleton=lambda p: singleton_key(p["tenant_id"], p["source"]))]
STARTUP = [reconcile_schedules]
