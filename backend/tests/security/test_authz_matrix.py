"""Authorization matrix: every route has exactly one explicit policy, and every role gets exactly what the policy
table (agentsearch/authz.py) says on every route. A new route without a policy fails here."""
import uuid

import pytest
from fastapi.routing import APIRoute

from agentsearch import authz
from agentsearch.api.app import create_app

from .conftest import ROLES, bearer

pytestmark = pytest.mark.integration

APP = create_app()
KNOWN = set(authz.PERMISSIONS) | {"admin", "self", "public", "operator", "operator_or_admin", "authenticated"}


def _policies(dep, out: set) -> set:
    for sub in dep.dependencies:
        if getattr(sub.call, "policy", None):
            out.add(sub.call.policy)
        _policies(sub, out)
    return out


def route_policy(route: APIRoute) -> str:
    found = _policies(route.dependant, set())
    specific = found - {"authenticated"}
    assert len(specific) <= 1, f"{route.path} {route.methods}: several policies {found}"
    return next(iter(specific)) if specific else ("authenticated" if found else "")


def api_routes(routes, prefix: str = ""):
    """Flatten the app's routes (this FastAPI keeps included routers lazily as _IncludedRouter); router-level
    dependencies are already part of each APIRoute."""
    for r in routes:
        if isinstance(r, APIRoute):
            yield prefix, r
        elif hasattr(r, "original_router"):
            yield from api_routes(r.original_router.routes, prefix + (r.include_context.prefix or ""))


ROUTES = [(r, m, pre + r.path) for pre, r in api_routes(APP.routes) for m in sorted(r.methods)]


def allowed_roles(policy: str) -> set[str]:
    if policy in authz.PERMISSIONS:
        return set(authz.roles_with(policy))
    if policy in ("admin", "operator_or_admin"):
        return {"admin"}
    if policy in ("self", "authenticated"):
        return set(ROLES)
    raise AssertionError(policy)


def test_every_route_has_one_known_policy():
    missing = [f"{m} {p}" for r, m, p in ROUTES if not route_policy(r)]
    assert not missing, f"routes without an explicit role policy: {missing}"
    unknown = {f"{m} {p}: {route_policy(r)}" for r, m, p in ROUTES if route_policy(r) not in KNOWN}
    assert not unknown
    assert len(ROUTES) > 60


def test_role_table_is_closed_and_least_privilege():
    assert set(authz.ROLE_PERMISSIONS) == set(ROLES)
    assert authz.ROLE_PERMISSIONS["admin"] == frozenset(authz.PERMISSIONS)
    # the auditor never reaches document content or connector data
    assert not authz.ROLE_PERMISSIONS["auditor"] & {"content", "connectors.read", "connectors.manage"}
    assert {"audit.read", "erasure.read"} <= authz.ROLE_PERMISSIONS["auditor"]
    # a security admin cannot administer members or connectors
    assert not authz.ROLE_PERMISSIONS["security_admin"] & {"users.manage", "connectors.manage", "tenant.manage"}


def _url(path: str) -> str:
    out, i = "", 0
    while i < len(path):
        if path[i] == "{":
            j = path.index("}", i)
            out += str(uuid.uuid4())
            i = j + 1
        else:
            out += path[i]
            i += 1
    return out


def _role_denied(r) -> bool:
    if r.status_code != 403:
        return False
    try:
        e = r.json()["error"]
    except Exception:
        return False
    return e.get("code") == "forbidden" and "required_permission" in (e.get("details") or {})


async def test_authz_matrix(roles):
    http = roles["http"]
    checked = 0
    problems = []
    for route, method, path in ROUTES:
        policy = route_policy(route)
        if policy in ("public", "operator") or method == "HEAD":
            continue
        ok_roles = allowed_roles(policy)
        url = _url(path)
        for role in ROLES:
            body = {} if method in ("POST", "PUT", "PATCH") else None
            r = await http.request(method, url, headers=bearer(roles["keys"][role]), json=body)
            denied = _role_denied(r)
            if role in ok_roles and denied:
                problems.append(f"{role} wrongly denied {method} {path} ({policy})")
            if role not in ok_roles and not denied:
                problems.append(f"{role} NOT denied {method} {path} ({policy}): {r.status_code} {r.text[:120]}")
            checked += 1
    assert not problems, "\n".join(problems)
    assert checked > 200


async def test_role_cannot_be_escalated_by_non_admins(roles):
    http = roles["http"]
    for role in ("member", "security_admin", "auditor"):
        r = await http.patch(f"/v1/tenant/users/{roles['ids'][role]}", headers=bearer(roles["keys"][role]),
                             json={"role": "admin"})
        assert r.status_code == 403
    r = await http.patch(f"/v1/tenant/users/{roles['ids']['auditor']}", headers=bearer(roles["keys"]["admin"]),
                         json={"role": "superuser"})
    assert r.status_code == 422


async def test_auditor_reads_audit_but_no_content(roles):
    http, h = roles["http"], bearer(roles["keys"]["auditor"])
    assert (await http.get("/v1/tenant/audit", headers=h)).status_code == 200
    assert (await http.get("/v1/tenant/audit/verify", headers=h)).json()["ok"] is True
    for method, path in (("POST", "/v1/search"), ("POST", "/v1/extract"), ("GET", f"/v1/documents/{uuid.uuid4()}"),
                         ("POST", "/v1/chat/messages"), ("GET", "/v1/connectors"), ("GET", "/v1/tenant/users")):
        r = await http.request(method, path, headers=h, json={"objective": "x"} if method == "POST" else None)
        assert _role_denied(r), (method, path, r.status_code)


async def test_other_tenant_admin_sees_nothing(roles):
    http = roles["http"]
    await http.get("/v1/tenant/audit.csv", headers=bearer(roles["keys"]["admin"]))  # an event in our tenant
    page = (await http.get("/v1/tenant/audit", headers=bearer(roles["other"]["api_key"]))).json()
    assert all(i["actor_email"] != "boss@sec.test" for i in page["items"])
