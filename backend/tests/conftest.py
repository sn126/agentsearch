"""Shared fixtures (owner: lead). Integration tests need `make infra-up` and migrations applied."""
import ipaddress
import os
import socket
import uuid

import pytest

# Deterministic by default: the fake LLM provider (llm/providers.py FakeProvider), no Anthropic key, and no
# non-loopback sockets. Tests that need a real model carry the `live_llm` marker and run only with
# `AS_TEST_LIVE_LLM=1 pytest -m live_llm` (or `--live-llm`). This must happen before agentsearch.config is read.
LIVE_LLM = os.environ.get("AS_TEST_LIVE_LLM") == "1"
if not LIVE_LLM:
    os.environ["AS_LLM_PROVIDER"] = "fake"
    os.environ["ANTHROPIC_API_KEY"] = "test-key-not-used"  # the fake provider never reads it; the SDK refuses empty

from agentsearch import db  # noqa: E402
from agentsearch.cli import bootstrap  # noqa: E402

LIVE_OPENAI_COMPAT = os.environ.get("AS_TEST_LIVE_OPENAI_COMPAT") == "1"


def pytest_addoption(parser):
    parser.addoption("--live-llm", action="store_true", help="run the live_llm tests (real model, network)")
    parser.addoption("--live-openai-compat", action="store_true",
                     help="run the live_openai_compat tests (local OpenAI-compatible model server, e.g. Ollama)")


def pytest_collection_modifyitems(config, items):
    excluded = []
    if not (LIVE_LLM or config.getoption("--live-llm")):
        excluded.append("live_llm")
    if not (LIVE_OPENAI_COMPAT or config.getoption("--live-openai-compat")):
        excluded.append("live_openai_compat")
    skipped = [i for i in items if any(m in i.keywords for m in excluded)]
    if skipped:
        config.hook.pytest_deselected(items=skipped)
        items[:] = [i for i in items if i not in skipped]


@pytest.fixture(autouse=True)
def _no_external_network(request, monkeypatch):
    """Fail any attempt to open a socket to a non-loopback host (unless the test is live_llm)."""
    if "live_llm" in request.keywords:
        return
    real_connect = socket.socket.connect

    def guarded(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6) and isinstance(address, tuple):
            host = str(address[0])
            try:
                ok = host == "localhost" or ipaddress.ip_address(host).is_loopback
            except ValueError:
                ok = False
            if not ok:
                raise RuntimeError(f"test tried to reach {host}: the default suite is offline (mark it live_llm)")
        return real_connect(self, address)

    monkeypatch.setattr(socket.socket, "connect", guarded)

@pytest.fixture
async def tenant_factory():
    """Create isolated tenants/users. Returns async fn(user_email, groups) -> dict(tenant_id,user_id,api_key,tenant)."""
    created: list[str] = []

    async def make(email: str = "alice@acme.test", groups: list[str] | None = None, tenant: str | None = None):
        name = tenant or f"t-{uuid.uuid4().hex[:10]}"
        created.append(name)
        info = await bootstrap(name, email, groups or [])
        info["tenant"] = name
        return info

    yield make
    # fire-and-forget audit events still in flight lock the tenant's audit chain head: finish them before the
    # cascade delete, or the two transactions can deadlock
    from agentsearch import audit
    await audit.drain()
    async with db.system_conn() as conn:
        for name in created:
            await conn.execute("DELETE FROM tenant WHERE name = %s", (name,))


@pytest.fixture(autouse=True, scope="session")
async def _close_pools():
    yield
    await db.close_pools()


@pytest.fixture
def exclusive_infra():
    """For tests that must own the shared task queues and the projector (they patch worker behaviour or
    assert that nothing else projected). The dev services (`make dev`) compete for that work, so these
    tests skip while the API is up: run them with `make test` and the dev services stopped."""
    import httpx

    from agentsearch.config import settings

    try:
        httpx.get(f"http://localhost:{settings().api_port}/healthz", timeout=0.5)
    except httpx.HTTPError:
        return
    pytest.skip("dev services are running; this test needs exclusive queues/projector (stop `make dev`)")


@pytest.fixture(params=["postgres", "postgres-tsvector", "opensearch"])
def search_backend(request, monkeypatch):
    """Run a search test against each chunk index backend the projector writes (AS_INDEX_BACKENDS; CI writes both),
    and the Postgres backend in both lexical modes (BM25 via pg_textsearch when installed, and the tsvector
    fallback). A backend that is not configured is skipped, so the suite also runs on a Postgres-only stack."""
    from agentsearch import index
    from agentsearch.config import settings
    from agentsearch.index import pg

    backend, _, lexical = request.param.partition("-")
    if backend not in index.writer_names():
        pytest.skip(f"chunk index backend {backend} not configured (AS_INDEX_BACKENDS)")
    monkeypatch.setattr(settings(), "search_backend", backend)
    if backend == "postgres":
        monkeypatch.setattr(settings(), "pg_lexical", lexical or "auto")
        pg.reset_probe()
    yield request.param
    pg.reset_probe()
