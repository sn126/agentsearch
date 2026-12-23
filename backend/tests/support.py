"""Shared test helpers."""
import contextlib

from agentsearch import db
from agentsearch.tasks import queue
from agentsearch.workflows import connector_sync as cs


def take_session_cookie(resp, http=None) -> str:
    """The session token from a response's Set-Cookie (the HttpOnly browser session). Clears the test
    client's cookie jar so later requests in the test authenticate only as they say."""
    from agentsearch.config import settings
    name = settings().session_cookie_name + "="
    for h in resp.headers.get_list("set-cookie"):
        if h.startswith(name):
            if http is not None:
                http.cookies.clear()
            return h[len(name):].split(";", 1)[0]
    raise AssertionError(f"no {name} cookie in {resp.headers.get_list('set-cookie')}")


async def allow_file_roots(tenant_id, *roots) -> None:
    """Operator approval for tests: extra directories the tenant's files connectors may read."""
    async with db.system_conn() as conn:
        await conn.execute("UPDATE tenant SET allowed_file_roots = %s WHERE id = %s", ([str(r) for r in roots], tenant_id))


@contextlib.asynccontextmanager
async def workers(modules: list[str] | None = None, **kw):
    """An in-process task worker for the product's task kinds (schedules are not fired unless asked: other tests'
    connectors have schedules too). Yields the Worker."""
    from agentsearch.workflows.worker import build_worker

    kw.setdefault("fire_schedules", False)
    kw.setdefault("poll_s", 0.2)
    w = build_worker(modules, **kw)
    async with w:
        yield w


async def wait_task(task_id, timeout_s: float = 120) -> dict:
    """-> the finished task row."""
    return await queue.wait(task_id, timeout_s)


async def sync(tenant_id, cid, timeout_s: float = 120) -> dict:
    """Start a sync and wait for it (a worker must be running). -> the sync's result."""
    row = await queue.wait(await cs.start_sync(tenant_id, cid), timeout_s)
    return row["result"]
