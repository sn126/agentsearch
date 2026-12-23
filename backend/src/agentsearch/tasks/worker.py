"""The task worker: claims tasks per queue, runs their handlers in-process, keeps their leases alive, enforces
deadlines, sweeps expired leases and fires schedules.

Wake-up: LISTEN on `as_task_wake` / `as_task_cancel` is only a hint (it does not survive PgBouncer in transaction
mode); every queue is also polled every `poll_s`. Any number of workers may run against one database.

Deadlines (the semantics of the DEADLINE_MARGIN_S fix, workflows/agent_base.py): a handler gets the task's
deadline and is expected to finish on its own before it (an agent run stops at deadline - finalize reserve and
finalizes as timed_out). The worker's watchdog fires DEADLINE_MARGIN_S after the deadline, so the handler's own
timer always wins while it is healthy; only then does the worker cancel the handler and run the kind's
`on_deadline` hook, which finalizes the work as timed out. A task claimed after its deadline (all workers were
down, or the worker holding it died) also goes straight to `on_deadline`. Nothing is silently dropped.
"""
import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import psycopg

from agentsearch import db, tracing
from agentsearch.config import settings
from agentsearch.tasks import queue, schedules

log = logging.getLogger("agentsearch.tasks.worker")
DEADLINE_MARGIN_S = 2.0
CANCEL_WAIT_S = 5.0  # after cancelling a handler (deadline, lost lease, shutdown), wait at most this long
HOOK_ATTEMPTS_EXTRA = 3  # past max_attempts + this, give up even on the failure hook (poison task)


@dataclass
class Outcome:
    """Optional handler return value: the task's terminal state when it is not `completed` (e.g. a run that
    finalized as cancelled or timed_out records that state on its task too)."""
    state: str = "completed"
    result: Any = None
    error: str | None = None


@dataclass
class Kind:
    name: str
    run: Callable[["TaskContext"], Awaitable[Any]]
    queue: str | None = None
    on_deadline: Callable[["TaskContext"], Awaitable[Any]] | None = None  # finalize as timed out
    on_failure: Callable[["TaskContext", str], Awaitable[Any]] | None = None  # attempts exhausted
    singleton: Callable[[dict[str, Any]], str | None] | None = None  # key for scheduled fires
    max_attempts: int = 3  # for scheduled fires


class TaskContext:
    def __init__(self, row: dict[str, Any], db_now: datetime):
        self.row = row
        self.id: str = str(row["id"])
        self.kind: str = row["kind"]
        self.tenant_id: str | None = str(row["tenant_id"]) if row["tenant_id"] else None
        self.payload: dict[str, Any] = row["payload"] or {}
        self.attempt: int = row["attempts"]
        self.max_attempts: int = row["max_attempts"]
        self.checkpoint: dict[str, Any] | None = row["checkpoint"]
        self.deadline_at: datetime | None = row["deadline_at"]
        self.created_at: datetime = row["created_at"]
        self.key: str | None = row["idempotency_key"] or row["singleton_key"]
        self._db_now, self._mono = db_now, asyncio.get_running_loop().time()
        self.cancel_requested = row["cancel_requested_at"] is not None
        self._cancel_cbs: list[Callable[[], Any]] = []
        self._fired = False
        self.lost = False

    def now(self) -> datetime:
        """Database time (the clock deadlines are written in), advanced by this process's monotonic clock."""
        return self._db_now + timedelta(seconds=asyncio.get_running_loop().time() - self._mono)

    def remaining_s(self) -> float | None:
        return None if self.deadline_at is None else (self.deadline_at - self.now()).total_seconds()

    async def save(self, checkpoint: dict[str, Any]) -> None:
        """Persist handler state; a retried attempt starts with it in `checkpoint`. Raises LeaseLost."""
        await queue.save_checkpoint(self.id, self.attempt, checkpoint)
        self.checkpoint = checkpoint

    def on_cancel(self, fn: Callable[[], Any]) -> None:
        """Call `fn` when a cancel is requested (at once if it already was)."""
        self._cancel_cbs.append(fn)
        if self._fired or self.cancel_requested:
            self._fired = True
            fn()

    def _cancel(self) -> None:
        self.cancel_requested = True
        if self._fired:
            return
        self._fired = True
        for fn in self._cancel_cbs:
            try:
                fn()
            except Exception:
                log.exception("cancel callback of task %s failed", self.id)


def _parse_queues(spec: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for part in spec.split(","):
        if part.strip():
            name, _, n = part.strip().partition(":")
            out[name.strip()] = int(n or 1)
    return out


class Worker:
    def __init__(self, kinds: dict[str, Kind], queues: dict[str, int] | None = None, *, lease_s: float | None = None,
                 poll_s: float | None = None, sweep_s: float | None = None, fire_schedules: bool = True,
                 fire_kinds: list[str] | None = None, worker_id: str | None = None):
        """fire_schedules: this worker also fires due schedules (any number of workers may; each fire happens
        once). fire_kinds: only schedules of these kinds (default: all)."""
        s = settings()
        self.kinds = kinds
        self.queues = queues or _parse_queues(s.worker_queues)
        self.lease_s = lease_s or s.task_lease_s
        self.poll_s = poll_s or s.task_poll_s
        self.sweep_s = sweep_s or max(0.5, min(5.0, self.lease_s / 3))
        self.fire_schedules = fire_schedules
        self.fire_kinds = fire_kinds
        self.id = worker_id or queue.worker_identity()
        self.running: dict[str, tuple[asyncio.Task, TaskContext, str]] = {}
        self._last_beat: dict[str, float] = {}
        self._wake = {q: asyncio.Event() for q in self.queues}
        self._stopping = False
        self._loops: list[asyncio.Task] = []
        self._releasing: set[str] = set()

    # ------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        loops = [self._listen(), self._heartbeat_loop(), self._maintenance_loop(),
                 *(self._dispatch(q) for q in self.queues)]
        self._loops = [asyncio.create_task(c) for c in loops]
        log.info("worker %s started: queues %s, lease %.0fs", self.id, self.queues, self.lease_s)

    async def run_forever(self) -> None:
        await self.start()
        await asyncio.gather(*self._loops)

    async def shutdown(self, grace_s: float = 0.0) -> None:
        """Stop claiming; give running handlers `grace_s` to finish, then cancel them and hand their tasks back
        without counting the attempt (another worker resumes them from their checkpoint)."""
        self._stopping = True
        for ev in self._wake.values():
            ev.set()
        if grace_s and self.running:
            await asyncio.wait([t for t, _, _ in self.running.values()], timeout=grace_s)
        for tid, (t, _ctx, _q) in list(self.running.items()):
            self._releasing.add(tid)
            t.cancel()
        if self.running:
            await asyncio.wait([t for t, _, _ in self.running.values()], timeout=CANCEL_WAIT_S)
        for t in self._loops:
            t.cancel()
        await asyncio.gather(*self._loops, return_exceptions=True)

    async def __aenter__(self) -> "Worker":
        await self.start()
        return self

    async def __aexit__(self, *exc) -> None:
        await self.shutdown()

    # ------------------------------------------------------------ loops

    async def _listen(self) -> None:
        delay = 1.0
        while not self._stopping:
            try:
                conn = await psycopg.AsyncConnection.connect(
                    settings().system_database_url, autocommit=True, **db.tls_kwargs(settings().system_database_url))
                async with conn:
                    await conn.execute(f"LISTEN {queue.WAKE_CHANNEL}")
                    await conn.execute(f"LISTEN {queue.CANCEL_CHANNEL}")
                    delay = 1.0
                    async for n in conn.notifies():
                        if n.channel == queue.WAKE_CHANNEL:
                            ev = self._wake.get(n.payload)
                            if ev is not None:
                                ev.set()
                        elif n.channel == queue.CANCEL_CHANNEL and n.payload in self.running:
                            self.running[n.payload][1]._cancel()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("task LISTEN connection failed (%s); polling only, retrying in %.0fs", e, delay)
                await asyncio.sleep(delay)
                delay = min(30.0, delay * 2)

    async def _dispatch(self, q: str) -> None:
        slots = self.queues[q]
        ev = self._wake[q]
        while not self._stopping:
            ev.clear()
            free = slots - sum(1 for _, _, qq in self.running.values() if qq == q)
            if free > 0:
                try:
                    rows = await queue.claim(q, free, self.id, self.lease_s)
                except Exception as e:
                    log.warning("claim on %s failed: %s", q, e)
                    rows = []
                for row in rows:
                    ctx = TaskContext(row, row["db_now"])
                    t = asyncio.create_task(self._execute(ctx), name=f"task-{ctx.kind}-{ctx.id}")
                    self.running[ctx.id] = (t, ctx, q)
                    self._last_beat[ctx.id] = asyncio.get_running_loop().time()
                    t.add_done_callback(lambda _t, tid=ctx.id, qq=q: self._done(tid, qq))
                if rows and len(rows) == free:
                    continue  # maybe more waiting: claim again once a slot frees (the done callback wakes us)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(ev.wait(), self.poll_s)

    def _done(self, tid: str, q: str) -> None:
        self.running.pop(tid, None)
        self._last_beat.pop(tid, None)
        self._releasing.discard(tid)
        ev = self._wake.get(q)
        if ev is not None:
            ev.set()

    async def _heartbeat_loop(self) -> None:
        every = max(0.2, self.lease_s / 3)
        loop = asyncio.get_running_loop()
        while True:
            await asyncio.sleep(every)
            held = {tid: ctx.attempt for tid, (_, ctx, _) in self.running.items() if not ctx.lost}
            if not held:
                continue
            try:
                alive = await queue.heartbeat(held, self.lease_s)
            except Exception as e:
                log.warning("heartbeat failed: %s", e)
                alive = None
            now = loop.time()
            for tid in held:
                entry = self.running.get(tid)
                if entry is None:
                    continue
                t, ctx, _ = entry
                if alive is not None and tid in alive:
                    self._last_beat[tid] = now
                    if alive[tid]["cancel_requested_at"] is not None:
                        ctx._cancel()
                elif alive is not None or now - self._last_beat.get(tid, now) > self.lease_s * 0.8:
                    # the row moved on (swept, deleted) or we could not renew in time: another worker may own it
                    # now, so stop our copy without writing anything (self-fencing)
                    log.warning("lost the lease on task %s (%s); stopping it here", tid, ctx.kind)
                    ctx.lost = True
                    t.cancel()

    async def _maintenance_loop(self) -> None:
        while True:
            try:
                swept = await queue.sweep_expired()
                for r in swept:
                    log.warning("task %s (%s) lease expired after attempt %s: requeued", r["id"], r["kind"],
                                r["attempts"])
                if self.fire_schedules:
                    for f in await schedules.fire_due(self.task_opts, kinds=self.fire_kinds):
                        log.info("schedule %s fired for %s: %s", f["schedule_id"], f["fire_at"],
                                 "skipped (still running)" if f["skipped"] else f["task_id"])
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("task maintenance failed: %s", e)
            await asyncio.sleep(self.sweep_s)

    def task_opts(self, kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Enqueue options for a scheduled fire of `kind` (a kind this worker does not run gets the defaults)."""
        k = self.kinds.get(kind)
        if k is None:
            return {}
        return {"queue": k.queue, "singleton_key": k.singleton(payload) if k.singleton else None,
                "max_attempts": k.max_attempts}

    # ------------------------------------------------------------ one task

    async def _execute(self, ctx: TaskContext) -> None:
        kind = self.kinds.get(ctx.kind)
        with tracing.span(f"RunTask:{ctx.kind}", **{"agentsearch.task.id": ctx.id,
                                                    "agentsearch.task.attempt": ctx.attempt}) as sp:
            try:
                if kind is None:
                    await queue.finish(ctx.id, ctx.attempt, "failed", error=f"no handler for kind {ctx.kind}")
                    return
                rem = ctx.remaining_s()
                if rem is not None and rem <= 0:
                    await self._hook_deadline(kind, ctx)
                    return
                if ctx.attempt > ctx.max_attempts:
                    await self._hook_failure(kind, ctx, "abandoned")
                    return
                await self._run_handler(kind, ctx)
            except asyncio.CancelledError:
                if ctx.id in self._releasing:
                    with contextlib.suppress(Exception):
                        await asyncio.shield(queue.release(ctx.id, ctx.attempt))
                return  # lost lease: the new owner carries on
            except queue.LeaseLost:
                log.warning("task %s (%s): lease lost mid-run", ctx.id, ctx.kind)
            except Exception as e:
                sp.record_exception(e)
                log.exception("task %s (%s) failed", ctx.id, ctx.kind)

    async def _run_handler(self, kind: Kind, ctx: TaskContext) -> None:
        h = asyncio.create_task(kind.run(ctx))
        rem = ctx.remaining_s()
        try:
            done, _ = await asyncio.wait({h}, timeout=None if rem is None else rem + DEADLINE_MARGIN_S)
        except asyncio.CancelledError:
            h.cancel()
            with contextlib.suppress(BaseException):
                await asyncio.wait({h}, timeout=CANCEL_WAIT_S)
            raise
        if not done:  # the handler overran its deadline: stop it and finalize as timed out
            log.warning("task %s (%s) overran its deadline; finalizing as timed out", ctx.id, ctx.kind)
            h.cancel()
            await asyncio.wait({h}, timeout=CANCEL_WAIT_S)
            await self._hook_deadline(kind, ctx)
            return
        exc = h.exception() if not h.cancelled() else asyncio.CancelledError()
        if exc is None:
            r = h.result()
            out = r if isinstance(r, Outcome) else Outcome("completed", r)
            await queue.finish(ctx.id, ctx.attempt, out.state, result=out.result, error=out.error)
            return
        if isinstance(exc, queue.LeaseLost) or ctx.lost:
            raise queue.LeaseLost(ctx.id)
        err = f"{type(exc).__name__}: {exc}"[:500]
        rem = ctx.remaining_s()
        if ctx.attempt < ctx.max_attempts and (rem is None or rem > 0):
            delay = queue.backoff_s(ctx.attempt)
            log.warning("task %s (%s) attempt %s failed (%s); retrying in %.1fs", ctx.id, ctx.kind, ctx.attempt,
                        err, delay)
            await queue.retry_later(ctx.id, ctx.attempt, err, delay)
            return
        log.error("task %s (%s) failed after %s attempts: %s", ctx.id, ctx.kind, ctx.attempt, err)
        await self._hook_failure(kind, ctx, "failed", err)

    async def _hook_deadline(self, kind: Kind, ctx: TaskContext) -> None:
        if kind.on_deadline is not None and ctx.attempt <= ctx.max_attempts + HOOK_ATTEMPTS_EXTRA:
            try:
                await kind.on_deadline(ctx)
            except Exception:
                log.exception("deadline hook of task %s (%s) failed", ctx.id, ctx.kind)
        await queue.finish(ctx.id, ctx.attempt, "timed_out", error="deadline exceeded")

    async def _hook_failure(self, kind: Kind, ctx: TaskContext, reason: str, error: str | None = None) -> None:
        if kind.on_failure is not None and ctx.attempt <= ctx.max_attempts + HOOK_ATTEMPTS_EXTRA:
            try:
                await kind.on_failure(ctx, reason)
            except Exception:
                log.exception("failure hook of task %s (%s) failed", ctx.id, ctx.kind)
        await queue.finish(ctx.id, ctx.attempt, "failed", error=error or reason)


def collect(modules: list[str]) -> tuple[dict[str, Kind], list[Callable[[], Awaitable[Any]]]]:
    """Kinds (`TASKS`) and startup hooks (`STARTUP`, async no-arg fns) of the given modules."""
    import importlib

    kinds: dict[str, Kind] = {}
    startup: list[Callable[[], Awaitable[Any]]] = []
    for name in modules:
        try:
            mod = importlib.import_module(name)
        except ImportError as e:
            log.warning("skipping %s: %s", name, e)
            continue
        for k in getattr(mod, "TASKS", []):
            kinds[k.name] = k
        startup.extend(getattr(mod, "STARTUP", []))
    return kinds, startup
