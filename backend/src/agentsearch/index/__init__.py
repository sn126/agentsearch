"""Chunk index backends (index/base.py) and the configuration that picks them:
AS_SEARCH_BACKEND (read path, default postgres) and AS_INDEX_BACKENDS (projector writers, default: the read one).
Rollback from postgres to opensearch is a config change: write both (AS_INDEX_BACKENDS=postgres,opensearch), then
switch AS_SEARCH_BACKEND."""
from agentsearch.config import settings
from agentsearch.index.base import ChunkIndex

BACKENDS = ("postgres", "opensearch")
_instances: dict[str, ChunkIndex] = {}


def get(name: str | None = None) -> ChunkIndex:
    name = name or settings().search_backend
    if name not in _instances:
        if name == "postgres":
            from agentsearch.index.pg import PostgresChunkIndex
            _instances[name] = PostgresChunkIndex()
        elif name == "opensearch":
            from agentsearch.index.opensearch import OpenSearchChunkIndex
            _instances[name] = OpenSearchChunkIndex()
        else:
            raise ValueError(f"unknown chunk index backend {name!r} (one of {', '.join(BACKENDS)})")
    return _instances[name]


def writer_names() -> list[str]:
    names = [n.strip() for n in settings().index_backends.split(",") if n.strip()] or [settings().search_backend]
    for n in names:
        if n not in BACKENDS:
            raise ValueError(f"AS_INDEX_BACKENDS: unknown backend {n!r}")
    return list(dict.fromkeys(names))


def writers() -> list[ChunkIndex]:
    return [get(n) for n in writer_names()]


def configured() -> set[str]:
    """Every backend the deployment uses (read or write)."""
    return {settings().search_backend, *writer_names()}


async def describe() -> dict:
    """The search backend, its lexical mode and the projector's writers (admin health, startup log)."""
    name = settings().search_backend
    if name == "postgres":
        from agentsearch.index import pg
        await pg.lexical_mode()
        info = dict(pg._state)
    else:
        info = {"backend": name, "lexical": "bm25 (opensearch)"}
    return {**info, "writers": writer_names()}


async def setup_all() -> dict[str, dict]:
    """Create/verify every configured backend and return what each found (logged at startup)."""
    return {n: await get(n).setup() for n in sorted(configured())}
