"""Security suite: authz matrix, CSRF and cookies, headers, audit chain, envelope
encryption and key rotation, TLS to Postgres, prompt-injection containment. Real Postgres, in-process app."""
import httpx
import pytest

from agentsearch import audit
from agentsearch.api.app import create_app
from agentsearch.cli import bootstrap

ROLES = ("admin", "member", "security_admin", "auditor")


def bearer(key):
    return {"Authorization": f"Bearer {key}"}


@pytest.fixture
async def http():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://localhost:8180",
                                 headers={"origin": "http://localhost:3000"}) as c:
        yield c
    await audit.drain()


@pytest.fixture
async def roles(http, tenant_factory):
    """A tenant with one user per role (keys in `keys`), plus a second tenant's admin for isolation checks."""
    admin = await tenant_factory("boss@sec.test", ["eng"])
    out = {"tid": admin["tenant_id"], "tenant": admin["tenant"], "http": http,
           "keys": {"admin": admin["api_key"]}, "ids": {"admin": admin["user_id"]}}
    for role in ROLES[1:]:
        u = await bootstrap(admin["tenant"], f"{role.replace('_', '-')}@sec.test", ["eng"], role)
        out["keys"][role] = u["api_key"]
        out["ids"][role] = u["user_id"]
    other = await tenant_factory("boss@other-sec.test", [])
    out["other"] = other
    return out
