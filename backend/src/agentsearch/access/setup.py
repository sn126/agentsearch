"""The pilot setup checklist (docs/pilot-setup.md): each step's state computed from what the workspace has, so the
admin console can walk a new workspace's admin through it and show what is left."""
from __future__ import annotations

from typing import Any
from uuid import UUID

from psycopg import AsyncConnection

from agentsearch.access import status as S


def _step(id_: str, title: str, status: str, detail: str, href: str, optional: bool = False) -> dict:
    return {"id": id_, "title": title, "status": status, "detail": detail, "href": href, "optional": optional}


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


async def steps(conn: AsyncConnection, tenant_id: UUID | str) -> dict[str, Any]:
    t = str(tenant_id)
    out = []
    # 1. identity provider (OIDC sign-in)
    oidc = await (await conn.execute("SELECT issuer FROM tenant_oidc LIMIT 1")).fetchone()
    out.append(_step("idp", "Connect your identity provider", "done" if oidc else "todo",
                     f"Single sign-on is configured with {oidc['issuer']}." if oidc else
                     "Configure OIDC single sign-on (Entra ID, Okta, Google) so people sign in with their work "
                     "account.", "/settings"))
    # 2. users and groups: SCIM provisioning or a directory pull
    scim = await (await conn.execute(  # scim_token has no RLS: filtered by tenant here
        "SELECT count(*) FILTER (WHERE revoked_at IS NULL) AS active, "
        "count(*) FILTER (WHERE revoked_at IS NULL AND last_used_at IS NOT NULL) AS used "
        "FROM scim_token WHERE tenant_id = %s", (t,))).fetchone()
    dirs = await (await conn.execute(
        """SELECT s.source, (SELECT max(finished_at) FROM directory_sync_run r WHERE r.tenant_id = s.tenant_id
                               AND r.source = s.source AND r.status = 'completed' AND NOT r.dry_run) AS synced
             FROM directory_source s""")).fetchall()
    synced = [d["source"] for d in dirs if d["synced"]]
    if scim["used"] or synced:
        how = ["SCIM provisioning is active"] if scim["used"] else []
        how += [f"the {s} directory is synced" for s in synced]
        out.append(_step("directory", "Sync users and groups", "done", "; ".join(how).capitalize() + ".",
                         "/admin/permissions"))
    elif scim["active"] or dirs:
        out.append(_step("directory", "Sync users and groups", "warn",
                         "A SCIM token exists but your identity provider has not used it yet." if scim["active"]
                         else "A directory is configured but has not completed a sync yet.", "/admin/members"))
    else:
        out.append(_step("directory", "Sync users and groups", "todo",
                         "Create a SCIM token and add it to your identity provider's provisioning settings, so "
                         "groups used in document permissions resolve to people.", "/admin/members"))
    # 3. a source, synced
    perms = await S.connector_permissions(conn, tenant_id)
    cs = perms["connectors"]
    docs = sum(c["documents"] for c in cs)
    synced_c = [c for c in cs if c["last_acl_sync_at"]]
    if synced_c and docs:
        out.append(_step("source", "Connect a document source", "done",
                         f"{_plural(len(cs), 'source')} connected, {_plural(docs, 'document')} indexed.",
                         "/connectors"))
    elif cs:
        out.append(_step("source", "Connect a document source", "warn",
                         "A source is connected but no sync has completed with documents yet.", "/connectors"))
    else:
        out.append(_step("source", "Connect a document source", "todo",
                         "Connect SharePoint, a file share or Google Drive on the Connectors page.", "/connectors"))
    # 4. permissions resolve
    no_acl = sum(c["documents_without_acl"] for c in cs)
    unresolved = perms["unresolved_total"]
    if not docs:
        out.append(_step("permissions", "Check that permissions resolve", "todo",
                         "After the first sync, check that every document has permissions and that the people and "
                         "groups they name are known.", "/admin/permissions"))
    elif no_acl or unresolved:
        bits = ([f"{_plural(no_acl, 'document')} without permissions (visible to nobody)"] if no_acl else []) + \
               ([f"{_plural(unresolved, 'principal')} named in permissions but unknown (they grant nothing)"]
                if unresolved else [])
        out.append(_step("permissions", "Check that permissions resolve", "warn", "; ".join(bits).capitalize() + ".",
                         "/admin/permissions"))
    else:
        out.append(_step("permissions", "Check that permissions resolve", "done",
                         "Every document has permissions and every principal they name is known.",
                         "/admin/permissions"))
    # 5. models: routing valid and every routed model measured by the doctor
    from agentsearch.llm import routing
    try:
        r = routing.routing()
        problems = r.problems()
        routed = sorted({c["model"] for c in r.table()})
        missing = [m for m in routed if m not in r.measured]
        if problems:
            out.append(_step("models", "Check the models", "warn", f"{_plural(len(problems), 'routing problem')}: "
                             f"{problems[0]}", "/admin/models"))
        elif missing:
            out.append(_step("models", "Run the model doctor", "todo",
                             f"Measure {', '.join(missing)} with the model doctor so each stage gets a model that "
                             "can do it.", "/admin/models"))
        else:
            out.append(_step("models", "Run the model doctor", "done",
                             f"All {_plural(len(routed), 'routed model')} measured; routing is valid.",
                             "/admin/models"))
    except routing.RoutingError as e:
        out.append(_step("models", "Check the models", "warn", f"Model routing is refused: {e}", "/admin/models"))
    # 6. access probes
    pr = await (await conn.execute(
        """SELECT count(*) FILTER (WHERE expect = 'allow') AS allow, count(*) FILTER (WHERE expect = 'deny') AS deny,
                  count(*) FILTER (WHERE last_result IS DISTINCT FROM 'pass') AS failing FROM access_probe""")).fetchone()
    if pr["allow"] and pr["deny"] and not pr["failing"]:
        out.append(_step("probes", "Verify access with leak probes", "done",
                         f"{_plural(pr['allow'] + pr['deny'], 'probe')} pass (people see what they should and "
                         "nothing else).", "/admin/access"))
    elif pr["failing"]:
        out.append(_step("probes", "Verify access with leak probes", "warn",
                         f"{_plural(pr['failing'], 'probe')} not passing: open Access to see why.", "/admin/access"))
    else:
        out.append(_step("probes", "Verify access with leak probes", "todo",
                         "Add at least one probe for a document someone must see and one for a document they must "
                         "not see (for example an HR file and a person outside HR).", "/admin/access"))
    # 7. oversharing review
    seen = await (await conn.execute(
        "SELECT max(at) AS at FROM access_log WHERE tenant_id = %s AND action = 'overshare_report_viewed'",
        (t,))).fetchone()
    out.append(_step("oversharing", "Review overshared content", "done" if seen["at"] else "todo",
                     "The overshared-content report was reviewed." if seen["at"] else
                     "See which documents everyone can open and fix the sharing at the source before people rely "
                     "on answers.", "/admin/oversharing", optional=True))
    # 8. retention
    pol = await (await conn.execute("SELECT kind FROM retention_policy")).fetchall()
    kinds = sorted({p["kind"] for p in pol})
    out.append(_step("retention", "Set retention and legal hold", "done" if kinds else "todo",
                     f"Policies set: {', '.join(kinds)}." if kinds else
                     "Deployment defaults apply (chat history 90 days, superseded versions 30 days). Confirm or set "
                     "your own, and place a legal hold if one applies.", "/admin/erasure"))
    # 9. roles
    roles = await (await conn.execute(
        "SELECT role, count(*) AS n FROM app_user WHERE kind = 'human' GROUP BY role")).fetchall()
    rmap = {r["role"]: r["n"] for r in roles}
    out.append(_step("roles", "Assign security and audit roles", "done" if (rmap.get("security_admin") or
                                                                           rmap.get("auditor")) else "todo",
                     "; ".join(f"{_plural(n, r.replace('_', ' '))}" for r, n in sorted(rmap.items())) + ".",
                     "/admin/members", optional=True))
    # 10. audit chain verified
    v = await (await conn.execute(
        "SELECT details FROM access_log WHERE tenant_id = %s AND action = 'audit_verified' ORDER BY id DESC LIMIT 1",
        (t,))).fetchone()
    ok = bool(v and (v["details"] or {}).get("ok"))
    out.append(_step("audit", "Verify the audit trail", "done" if ok else ("warn" if v else "todo"),
                     "The audit hash chain verified intact." if ok else
                     ("The last verification found a problem: open Audit." if v else
                      "Run the audit chain verification once so you know the trail is intact."),
                     "/admin/audit", optional=True))
    return {"steps": out, "done": sum(s["status"] == "done" for s in out), "total": len(out)}

