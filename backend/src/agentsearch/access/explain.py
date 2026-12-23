"""Why can (or cannot) user U see document D: the verdict, the ACL entries that matched, and for each the membership
path user → group → … → entry through the identity graph (shortest, over the edges that build the closure)."""
from __future__ import annotations

from collections import deque
from typing import Any
from uuid import UUID

from psycopg import AsyncConnection

from agentsearch import acl, identity
from agentsearch.access import reach as R


class NotFound(Exception):
    pass


async def resolve_user(conn: AsyncConnection, tenant_id: UUID | str, ref: str) -> dict[str, Any]:
    """A user named by email, `user:<email>` or account id -> {key, email, display_name, state, has_account, role,
    kind, user_id, principal_id, known}. Raises NotFound for an unknown account id or a group key."""
    ref = (ref or "").strip()
    account = None
    try:
        uid = UUID(ref)
    except ValueError:
        uid = None
    if uid is not None:
        account = await (await conn.execute(
            "SELECT id, email, display_name, role, kind FROM app_user WHERE id = %s", (uid,))).fetchone()
        if account is None:
            raise NotFound("no account with this id")
        email = account["email"].strip().lower()
    else:
        if ref.startswith("group:") or not ref:
            raise NotFound("name a user (email or user:<email>), not a group")
        email = ref.removeprefix("user:").strip().lower()
        account = await (await conn.execute(
            "SELECT id, email, display_name, role, kind FROM app_user WHERE lower(email) = %s", (email,))).fetchone()
    p = await identity.find(conn, tenant_id, identity.user_key(email))
    if p is not None and p["kind"] == "group":
        raise NotFound("this key names a group, not a user")
    return {"key": identity.user_key(email), "email": email,
            "display_name": (account or {}).get("display_name") or (p or {}).get("display_name"),
            "state": p["state"] if p else "active", "has_account": account is not None,
            "role": account["role"] if account else None, "account_kind": account["kind"] if account else None,
            "user_id": account["id"] if account else None, "principal_id": p["id"] if p else None,
            "known": p is not None or account is not None}


async def effective_principals(conn: AsyncConnection, tenant_id: UUID | str, user: dict) -> tuple[bool, set[str]]:
    """(active, P) exactly as acl.principals_for builds it for a request by this user."""
    active, keys = await identity.effective_keys(conn, tenant_id, user["email"])
    if not active:
        return False, set()
    ps = {"public", user["key"], *keys}
    d = acl.member_domain(user["email"], user["account_kind"] or "human", await acl.verified_domains(conn, tenant_id))
    if d:
        ps.add(f"domain:{d}")
    return True, ps


async def _paths(conn: AsyncConnection, tenant_id: UUID | str, user: dict, targets: dict[str, str]) -> list[dict]:
    """For each matched ACL key (key -> effect), the shortest membership chain from the user to a principal that
    answers to the key. `public` and `domain:` grants have no chain (special)."""
    out: list[dict] = []
    me = {"key": user["key"], "display_name": user["display_name"], "kind": "user", "source": None}
    pid = user["principal_id"]
    nodes: dict[int, dict] = {}
    edges: dict[int, list[tuple[int, str]]] = {}
    answers: dict[str, set[int]] = {}
    if pid is not None:
        anc = [r["ancestor_id"] for r in await (await conn.execute(
            "SELECT ancestor_id FROM principal_closure WHERE tenant_id = %s AND member_id = %s",
            (str(tenant_id), pid))).fetchall()]
        for r in await (await conn.execute(
                """SELECT p.id, p.key, p.kind, p.display_name, p.state,
                          array_remove(array_agg(a.key), NULL) AS aliases
                     FROM principal p LEFT JOIN principal_alias a ON a.principal_id = p.id
                    WHERE p.id = ANY(%s) GROUP BY p.id""", (anc,))).fetchall():
            nodes[r["id"]] = r
            for k in (r["key"], *r["aliases"]):
                answers.setdefault(k, set()).add(r["id"])
        for e in await (await conn.execute(
                """SELECT member_id, group_id, min(source) AS source FROM principal_membership
                    WHERE tenant_id = %s AND member_id = ANY(%s) AND group_id = ANY(%s)
                    GROUP BY member_id, group_id""", (str(tenant_id), anc, anc))).fetchall():
            edges.setdefault(e["member_id"], []).append((e["group_id"], e["source"]))
    for key, effect in targets.items():
        if key == "public" or key.startswith("domain:"):
            out.append({"effect": effect, "key": key, "via": [me], "special": "public" if key == "public" else "domain"})
            continue
        goal = {n for n in answers.get(key, set()) if nodes[n]["state"] == "active"}
        if pid is None or not goal:
            if key == user["key"]:
                out.append({"effect": effect, "key": key, "via": [me], "special": None})
            continue
        prev: dict[int, tuple[int, str] | None] = {pid: None}
        q, hit = deque([pid]), None
        while q:
            n = q.popleft()
            if n in goal:
                hit = n
                break
            for g, src in edges.get(n, []):
                if g not in prev and g in nodes:  # the closure ignores state on the way; only the end must be active
                    prev[g] = (n, src)
                    q.append(g)
        if hit is None:
            continue
        chain: list[dict] = []
        n = hit
        while n is not None:
            node, step = nodes[n], prev[n]
            chain.append({"key": node["key"], "display_name": node["display_name"], "kind": node["kind"],
                          "source": step[1] if step else None})
            n = step[0] if step else None
        chain.reverse()
        chain[0] = {**me, "key": chain[0]["key"]}
        out.append({"effect": effect, "key": key, "via": chain, "special": None})
    return out


def _name(user: dict) -> str:
    return user["display_name"] or user["email"]


def _summary(user: dict, doc: dict, decision: str, paths: list[dict]) -> str:
    who = _name(user)

    def via(effect: str) -> str:
        p = next((x for x in paths if x["effect"] == effect), None)
        if p is None:
            return ""
        if p["special"] == "public":
            return " (shared with everyone in the workspace)"
        if p["special"] == "domain":
            return f" (shared with everyone at {p['key'][7:]}, a verified domain)"
        hops = [h["display_name"] or h["key"] for h in p["via"][1:]]
        return f" through {' → '.join(hops)}" if hops else " (named directly)"

    if decision == "deleted":
        return "Nobody can see this document: it was deleted or is being erased."
    if decision == "no_acl":
        return "Nobody can see this document: its source reported no permissions for it."
    if decision == "user_inactive":
        return f"{who} cannot see anything: the account is deactivated in the directory."
    if decision == "denied":
        d = next((x for x in paths if x["effect"] == "deny"), None)
        return f"{who} cannot see this document: the deny entry {d['key'] if d else ''} matches{via('deny')}, " \
               "and deny wins over allow."
    if decision == "allowed":
        a = next((x for x in paths if x["effect"] == "allow"), None)
        return f"{who} can see this document: the allow entry {a['key'] if a else ''} matches{via('allow')}."
    return f"{who} cannot see this document: none of its allow entries matches the user or any of their groups."


async def explain(conn: AsyncConnection, tenant_id: UUID | str, user_ref: str, doc_id: str,
                  asker_principals: frozenset[str] = frozenset(), detail: bool = True) -> dict[str, Any]:
    """`detail=False` (probes) skips the per-entry reach and the membership paths."""
    user = await resolve_user(conn, tenant_id, user_ref)
    doc = await R.document(conn, doc_id)
    if doc is None:
        raise NotFound("document not found")
    allow, deny = list(doc["allow"]), list(doc["deny"])
    active, ps = await effective_principals(conn, tenant_id, user)
    matched_allow = [k for k in allow if k in ps]
    matched_deny = [k for k in deny if k in ps]
    if doc["deleted"]:
        decision = "deleted"
    elif not active:
        decision = "user_inactive"
    elif doc["acl_set_id"] is None:
        decision = "no_acl"
    elif matched_deny:
        decision = "denied"
    elif matched_allow:
        decision = "allowed"
    else:
        decision = "no_matching_allow"
    # the authoritative check: the predicate every read path uses
    sql_visible = bool(ps) and (await (await conn.execute(
        f"SELECT 1 FROM document d WHERE d.id = %s AND NOT d.deleted AND {acl.visible_clause()}",
        (doc_id, sorted(ps)))).fetchone()) is not None
    targets = {k: "deny" for k in matched_deny}
    targets.update({k: "allow" for k in matched_allow if k not in targets})
    if not detail:
        return {"visible": sql_visible, "decision": decision}
    paths = await _paths(conn, tenant_id, user, targets) if decision in ("allowed", "denied") else []
    ix = await R.user_index(conn, tenant_id)
    info = await R.principal_info(conn, tenant_id, allow + deny)

    def entries(keys: list[str], effect: str, matched: list[str]) -> list[dict]:
        return [{**R.entry(k, info, ix, effect), "matched": k in matched} for k in keys]

    asker_sees = bool(asker_principals) and (await (await conn.execute(
        f"SELECT 1 FROM document d WHERE d.id = %s AND NOT d.deleted AND {acl.visible_clause()}",
        (doc_id, sorted(asker_principals)))).fetchone()) is not None
    out_user = {k: user[k] for k in ("key", "email", "display_name", "state", "has_account", "role", "known")}
    return {"user": out_user, "document": R.doc_out(doc), "visible": sql_visible, "decision": decision,
            "consistent": sql_visible == (decision == "allowed"),
            "summary": _summary(user, doc, decision, paths),
            "allow": entries(allow, "allow", matched_allow), "deny": entries(deny, "deny", matched_deny),
            "paths": paths, "effective_keys": len(ps), "asker_can_see": asker_sees}
