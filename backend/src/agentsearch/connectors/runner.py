"""Run a connector op as a subprocess speaking the stdio NDJSON protocol."""
import asyncio
import json
import os
import sys
from collections.abc import Callable
from typing import Any

from agentsearch.config import settings

DEFAULT_TIMEOUTS = {"read": 600.0, "verify": 60.0, "check": 60.0, "diagnose": 90.0, "spec": 60.0}
KINDS = ("files", "gdrive", "sharepoint", "smb")


class ConnectorError(RuntimeError):
    def __init__(self, message: str, stderr: str = ""):
        super().__init__(message)
        self.stderr = stderr


def _command(kind: str, op: str) -> list[str]:
    return ["uv", "run", "--quiet", "--project", str(settings().connectors_project),
            "python", "-m", f"agentsearch_connectors.{kind}", op]


async def run_op(kind: str, op: str, payload: dict[str, Any], timeout: float | None = None,
                 on_record: Callable[[dict], None] | None = None) -> list[dict]:
    """Run `<kind> <op>` with `payload` on stdin; return the parsed NDJSON records.

    stdout is read line by line as the connector streams it; `on_record`, if given, is called for each record as it
    arrives (and the records are then not kept: the returned list is empty). Raises ConnectorError on non-zero exit,
    timeout or malformed output (stderr is attached)."""
    if kind not in KINDS:
        raise ConnectorError(f"unknown connector kind {kind!r}")
    env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
    env["PYTHONUNBUFFERED"] = "1"
    proc = await asyncio.create_subprocess_exec(
        *_command(kind, op), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, env=env, limit=64 * 1024 * 1024)
    limit = timeout if timeout is not None else DEFAULT_TIMEOUTS.get(op, 120.0)
    recs: list[dict] = []
    err_tail = bytearray()
    bad_line: list[str] = []

    async def drain_stderr() -> None:
        while chunk := await proc.stderr.read(65536):
            err_tail.extend(chunk)
            del err_tail[:-8000]

    async def pump() -> None:
        proc.stdin.write(json.dumps(payload).encode())
        await proc.stdin.drain()
        proc.stdin.close()
        # readline splits on b"\n" only (not U+2028, U+0085, \x1c..), which text may hold
        while line := await proc.stdout.readline():
            if not line.strip() or bad_line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                bad_line.append(line.decode(errors="replace")[:200])
                continue
            if on_record is not None:
                on_record(rec)
            else:
                recs.append(rec)
        await proc.wait()

    err_task = asyncio.create_task(drain_stderr())
    try:
        await asyncio.wait_for(pump(), limit)
        await err_task
    except TimeoutError:
        proc.kill()
        await proc.wait()
        err_task.cancel()
        raise ConnectorError(f"connector {kind} {op} timed out after {limit}s") from None
    except BaseException:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        err_task.cancel()
        raise
    stderr = err_tail.decode(errors="replace")[-4000:]
    if proc.returncode != 0:
        raise ConnectorError(f"connector {kind} {op} exited {proc.returncode}: {stderr[-500:]}", stderr)
    if bad_line:
        raise ConnectorError(f"connector {kind} {op} emitted invalid NDJSON: {bad_line[0]}", stderr)
    return recs


async def verify(kind: str, config: dict, source_id: str, user_email: str) -> dict:
    """Ask the source whether `user_email` can still read `source_id`.

    Returns {"outcome": ..., "content_hash": ...}; a connector failure yields outcome "unsupported"
    (the caller keeps the source, since Postgres remains the authority)."""
    try:
        recs = await run_op(kind, "verify",
                            {"config": config, "source_id": source_id, "user_email": user_email})
    except ConnectorError as e:
        print(f"verify failed: {e}", file=sys.stderr)
        return {"outcome": "unsupported", "content_hash": None, "error": str(e)}
    for r in recs:
        if r.get("type") == "verify":
            return {"outcome": r["outcome"], "content_hash": r.get("content_hash")}
    return {"outcome": "unsupported", "content_hash": None, "error": "no verify record"}
