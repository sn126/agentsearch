"""Activities: named async steps a task handler calls in-process (the agent loop's start, LLM step, tool call,
finalize; a sync's fetch and process). Same decorator shape the Temporal code used, so call sites barely change.

    @activity.defn(name="agent_llm_step")
    async def llm_step(p): ...

    await activity.call("agent_llm_step", p)   # handlers go through agent_base._act / retry() for policy

`heartbeat()` is a no-op outside a task; inside one it records liveness (the worker renews the lease on its own
schedule, so long activities need not call it). `info()` gives the current attempt and task.
"""
import contextvars
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

REGISTRY: dict[str, Callable[..., Awaitable[Any]]] = {}
logger = logging.getLogger("agentsearch.activity")


class ApplicationError(Exception):
    """A failed activity with a documented error code (`type`). `non_retryable` stops the retry loop."""

    def __init__(self, message: str, *, type: str | None = None, non_retryable: bool = False):
        super().__init__(message)
        self.message = message
        self.type = type
        self.non_retryable = non_retryable


class ActivityError(Exception):
    """An activity failed after its retries. `activity_type` names it; `__cause__` is the last error."""

    def __init__(self, activity_type: str, cause: BaseException | None = None):
        super().__init__(f"activity {activity_type} failed: {cause!r}")
        self.activity_type = activity_type
        self.cause = cause
        self.__cause__ = cause


class ActivityTimeout(Exception):
    """One attempt ran past its timeout."""


@dataclass
class Info:
    activity_type: str
    attempt: int = 1
    task_id: str | None = None
    workflow_id: str | None = None  # the task's key, for code that recorded Temporal workflow ids


_info: contextvars.ContextVar[Info | None] = contextvars.ContextVar("as_activity_info", default=None)
_beat: contextvars.ContextVar[Callable[[Any], None] | None] = contextvars.ContextVar("as_activity_beat", default=None)


def defn(fn: Callable | None = None, *, name: str | None = None):
    def wrap(f):
        REGISTRY[name or f.__name__] = f
        f.__activity_name__ = name or f.__name__
        return f
    return wrap(fn) if fn is not None else wrap


def in_activity() -> bool:
    return _info.get() is not None


def info() -> Info:
    i = _info.get()
    if i is None:
        raise RuntimeError("not in an activity")
    return i


def heartbeat(*details: Any) -> None:
    b = _beat.get()
    if b is not None:
        b(details[0] if details else None)


def bind(activity_type: str, attempt: int = 1, task_id: str | None = None, workflow_id: str | None = None,
         beat: Callable[[Any], None] | None = None) -> list:
    """Set the activity context for the current asyncio task; returns tokens for unbind()."""
    return [_info.set(Info(activity_type, attempt, task_id, workflow_id)), _beat.set(beat)]


def unbind(tokens: list) -> None:
    _info.reset(tokens[0])
    _beat.reset(tokens[1])


def get(name: str) -> Callable[..., Awaitable[Any]]:
    return REGISTRY[name]


async def call(name: str, *args: Any, attempts: int = 3, timeout_s: float | None = None, initial_s: float = 1.0,
               backoff: float = 2.0, max_interval_s: float = 30.0, non_retryable: tuple[str, ...] = (),
               task_id: str | None = None, workflow_id: str | None = None,
               fn: Callable[..., Awaitable[Any]] | None = None) -> Any:
    """Run activity `name` in this asyncio task with a retry policy (Temporal's defaults: 1 s, x2). Each attempt
    is bounded by `timeout_s`. An ApplicationError with non_retryable, or whose type / exception class name is in
    `non_retryable`, ends the loop. Raises ActivityError (cause = the last error) when it gives up. Cancellation
    passes straight through. Arguments are deep-copied per attempt: an activity never shares (or mutates) the
    caller's state, as with a serialising engine."""
    import asyncio
    import copy

    from agentsearch import tracing

    fn = fn or REGISTRY[name]
    last: BaseException | None = None
    for attempt in range(1, attempts + 1):
        tokens = bind(name, attempt, task_id, workflow_id)
        try:
            with tracing.span(f"RunActivity:{name}", **{"agentsearch.activity.attempt": attempt}):
                call_args = copy.deepcopy(args)
                if timeout_s is None:
                    return await fn(*call_args)
                cm = asyncio.timeout(timeout_s)
                try:
                    async with cm:
                        return await fn(*call_args)
                except TimeoutError:
                    if not cm.expired():
                        raise
                    raise ActivityTimeout(f"{name} attempt {attempt} took longer than {timeout_s:.0f}s") from None
        except ApplicationError as e:
            last = e
            if e.non_retryable or (e.type and e.type in non_retryable):
                break
        except Exception as e:
            last = e
            if type(e).__name__ in non_retryable:
                break
        finally:
            unbind(tokens)
        if attempt < attempts:
            logger.info("activity %s attempt %s failed (%s); retrying", name, attempt, type(last).__name__)
            await asyncio.sleep(min(max_interval_s, initial_s * backoff ** (attempt - 1)))
    raise ActivityError(name, last)
