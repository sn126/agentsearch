"""A fake directory (no HTTP) for the directory_sync tests: serves users / groups / members in small pages from a
state dict or a JSON file (re-read on every page, so a test can change the directory while workers run), and
appends one line per page request to an optional call log so tests can count reads across processes.

State: {"users": [DirUser fields], "groups": [DirGroup fields], "members": {group id: [DirMember fields]}}.
"""
import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path

from agentsearch.identity.directory import DirGroup, DirMember, DirUser, Page

PAGE = 2


def user(i: str, email: str, **kw) -> dict:
    return asdict(DirUser(id=i, key=f"user:{email}", **kw))


def group(i: str, email: str, **kw) -> dict:
    return asdict(DirGroup(id=i, key=f"group:{email}", **kw))


def member(i: str, kind: str = "user", key: str | None = None) -> dict:
    return asdict(DirMember(id=i, kind=kind, key=key))


class FakeDirectory:
    def __init__(self, source: str, state: dict | Path, delay_s: float = 0.0, calls: Path | None = None,
                 fail_with: Exception | None = None):
        self.source, self._state, self.delay_s, self.calls, self.fail_with = source, state, delay_s, calls, fail_with

    def state(self) -> dict:
        return json.loads(self._state.read_text()) if isinstance(self._state, Path) else self._state

    async def page(self, what: str, cursor: str | None = None, group: DirGroup | None = None) -> Page:
        if self.fail_with is not None:
            raise self.fail_with
        if self.calls is not None:
            with self.calls.open("a") as f:
                f.write(f"{what}:{group.id if group else ''}:{cursor or ''}\n")
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        st = self.state()
        items = st["members"].get(group.id, []) if what == "members" else st[what]
        cls = {"users": DirUser, "groups": DirGroup, "members": DirMember}[what]
        start = int(cursor or 0)
        nxt = str(start + PAGE) if start + PAGE < len(items) else None
        return Page([cls(**x) for x in items[start:start + PAGE]], nxt)


def opener(state: dict | Path, **kw):
    @asynccontextmanager
    async def open_source(tenant_id: str, source: str, cfg: dict):
        yield FakeDirectory(source, state, **kw)
    return open_source
