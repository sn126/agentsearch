"""HTTP request counting for the error-rate alert: per-minute buckets in Valkey.

Keys `as:http:<epoch_minute>:total` and `as:http:<epoch_minute>:5xx` (INCR, EXPIRE 2h), written by a
fire-and-forget task so the response path never waits for Valkey and Valkey errors never reach a request.
`/healthz` is not counted. The middleware must sit inside Starlette's ServerErrorMiddleware but outside the
router, and must see the 500 that the app's `Exception` handler produces: handlers for `Exception` run in
ServerErrorMiddleware, which is OUTSIDE every user middleware, so an exception escaping the app is counted here
as 5xx when it propagates through this middleware (and the status 500 is what the client gets).
"""
import asyncio
import logging
import time

from agentsearch import runlog
from agentsearch.api.base_path import route_path

log = logging.getLogger(__name__)

TTL_S = 2 * 3600
EXCLUDED_PATHS = frozenset({"/healthz"})
_pending: set[asyncio.Task] = set()
_last_error_log = 0.0


def _minute(now: float | None = None) -> int:
    return int((time.time() if now is None else now) // 60)


async def _record(minute: int, is_5xx: bool) -> None:
    global _last_error_log
    try:
        c = runlog.client()
        pipe = c.pipeline(transaction=False)
        keys = [f"as:http:{minute}:total"] + ([f"as:http:{minute}:5xx"] if is_5xx else [])
        for k in keys:
            pipe.incr(k)
            pipe.expire(k, TTL_S)
        await pipe.execute()
    except Exception as e:
        now = time.monotonic()
        if now - _last_error_log > 60:
            _last_error_log = now
            log.warning("http metrics write failed: %s", e)


def _schedule(is_5xx: bool) -> None:
    try:
        task = asyncio.get_running_loop().create_task(_record(_minute(), is_5xx))
        _pending.add(task)
        task.add_done_callback(_pending.discard)
    except Exception:
        log.debug("http metrics not scheduled", exc_info=True)


async def drain() -> None:
    while _pending:
        await asyncio.gather(*list(_pending), return_exceptions=True)


class RequestCountMiddleware:
    """Pure ASGI. Counts every HTTP response by status class."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or route_path(scope) in EXCLUDED_PATHS:
            return await self.app(scope, receive, send)
        status = 0

        async def send_counting(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_counting)
        except BaseException:
            if not status:  # the exception becomes a 500 in ServerErrorMiddleware
                status = 500
            raise
        finally:
            if status:
                _schedule(status >= 500)


async def http_counts(minutes: int) -> tuple[int, int]:
    """(total, 5xx) responses over the last `minutes` minutes, including the current one."""
    now = _minute()
    keys = [f"as:http:{m}:{kind}" for m in range(now - minutes + 1, now + 1) for kind in ("total", "5xx")]
    vals = await runlog.client().mget(keys)
    nums = [int(v or 0) for v in vals]
    return sum(nums[0::2]), sum(nums[1::2])
