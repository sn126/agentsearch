"""Role-based route policy. Every route declares exactly which permission it
needs through a dependency that carries a `policy` attribute; tests/security/test_authz_matrix.py enumerates the
app's routes, fails on any route without a policy, and checks every role against every route.

Roles (app_user.role):
  member          uses the product: search, chat, research, documents, monitors; own keys and sessions
  admin           everything in the tenant (members, connectors, SSO, SCIM, audit, erasure, budget)
  security_admin  member rights + SSO, SCIM tokens, audit log, erasure receipts, directory sync status, model
                  routing (read), access review (explain, audience, oversharing), coverage; no member/connector
                  administration
  auditor         audit log, chain verification, erasure receipts and own sessions only; no document content
No role bypasses document ACLs for content: admins administer, they do not read others' documents.

Policies that are not permissions:
  public      no credentials (sign-in flows, signup, health, handoff capability links, the SCIM bearer flow whose
              token is checked in the handler)
  operator    the deployment operator token (AS_ADMIN_TOKEN)
  operator_or_admin
"""
from fastapi import HTTPException

from agentsearch.types import Principal

ROLES = ("member", "admin", "security_admin", "auditor")

# permission -> what it guards
PERMISSIONS = {
    "self": "the caller's own profile, keys, sessions, budget, onboarding",
    "content": "search, extract, chat, research, documents, runs, monitors, suggestions",
    "connectors.read": "list connectors and their sync status (no secrets)",
    "connectors.manage": "create, change, delete, sync and diagnose connectors; OAuth connect; handoffs",
    "users.manage": "members, roles, groups, service accounts, other users' keys",
    "tenant.manage": "workspace settings and budget",
    "sso.manage": "OIDC single sign-on configuration",
    "scim.manage": "SCIM provisioning tokens",
    "audit.read": "the audit log, its CSV export and chain verification",
    "erasure.read": "erasure requests and receipts",
    "erasure.manage": "create erasure requests, retention policies, legal holds",
    "directory.read": "directory sync sources, schedules and run history (no secrets); configured by CLI",
    "models.read": "model routing per stage and tier, local_models_only, doctor results",
    "models.manage": "run the model doctor from the admin console",
    "access.review": "access explain, document audience, overshared-content report, connector permission status, "
                     "access probes: ACL metadata and titles, never content",
    "coverage.read": "documents per source and type, fact extraction and index status",
}

ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "member": frozenset({"self", "content", "connectors.read"}),
    "admin": frozenset(PERMISSIONS),
    "security_admin": frozenset({"self", "content", "connectors.read", "sso.manage", "scim.manage", "audit.read",
                                 "erasure.read", "directory.read", "models.read", "access.review", "coverage.read"}),
    "auditor": frozenset({"self", "audit.read", "erasure.read"}),
}
# Service accounts are role 'member' (database constraint) and limited further by their key scopes.
HUMAN_ONLY = frozenset(PERMISSIONS) - {"content", "connectors.read"}

NON_PERMISSION_POLICIES = ("public", "operator", "operator_or_admin", "authenticated")


def allowed(p: Principal, perm: str) -> bool:
    if perm in HUMAN_ONLY and p.kind != "human":
        return False
    return perm in ROLE_PERMISSIONS.get(p.role, frozenset())


def check(p: Principal, perm: str) -> Principal:
    if not allowed(p, perm):
        raise HTTPException(403, detail={
            "code": "forbidden", "message": f"your role ({p.role}) does not allow this ({PERMISSIONS[perm]})",
            "details": {"required_permission": perm, "role": p.role}})
    return p


def roles_with(perm: str) -> list[str]:
    return [r for r in ROLES if perm in ROLE_PERMISSIONS[r]]


def require_perm(perm: str):
    """Dependency: an authenticated principal whose role grants `perm`."""
    from fastapi import Depends

    from agentsearch.auth import require_principal

    assert perm in PERMISSIONS, perm

    async def dep(p: Principal = Depends(require_principal)) -> Principal:
        return check(p, perm)

    dep.policy = perm  # type: ignore[attr-defined]
    dep.__name__ = f"require_{perm.replace('.', '_')}"
    return dep


def public(reason: str):
    """Marker dependency for routes that take no credentials (or check a capability token themselves)."""

    async def dep() -> None:
        return None

    dep.policy = "public"  # type: ignore[attr-defined]
    dep.reason = reason  # type: ignore[attr-defined]
    return dep
