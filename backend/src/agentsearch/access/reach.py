"""Who can see what, for the whole workspace at once: the user → ACL keys index, a document's audience, and the
overshared-content report.

The population is every active user principal of the workspace (accounts and directory users who have not signed
in yet), service accounts excluded. A user's keys are the same set acl.principals_for() builds for a request:
the keys and alias keys of every active principal in the user's closure, plus `public`, plus `domain:<d>` when the
user's email domain is verified for the workspace. Reach of an acl_set = |∪ users(allow) − ∪ users(deny)|.

Cost: one query of Σ(keys per user) rows, then set arithmetic per acl_set (dedup'd ACLs, far fewer than
documents). Fine for pilots (thousands of users, thousands of sets); not measured at 100K documents and more.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from psycopg import AsyncConnection

from agentsearch.access import broad

MAX_FLAGGED_DOCS = 20_000  # the report ranks at most this many documents (most reached first)


@dataclass
class UserIndex:
    users: dict[int, dict[str, Any]] = field(default_factory=dict)  # principal id -> {key, display_name, email}
    by_key: dict[str, set[int]] = field(default_factory=dict)  # ACL key -> ids of users holding it

    @property
    def population(self) -> int:
        return len(self.users)

    def holders(self, key: str) -> set[int]:
        return self.by_key.get(key, set())

    def audience(self, allow: Iterable[str], deny: Iterable[str]) -> set[int]:
        allow, deny = list(allow), list(deny)
        if "public" in allow:
            out = set(self.users)
        else:
            out = set()
            for k in allow:
                out |= self.holders(k)
        for k in deny:
            if out:
                out -= self.holders(k)
        return out

    def reach(self, allow: Iterable[str], deny: Iterable[str]) -> int:
        allow, deny = list(allow), list(deny)
        if "public" in allow:  # common and large: count without building the full set when nothing is denied
            if not deny:
                return self.population
            blocked: set[int] = set()
            for k in deny:
                blocked |= self.holders(k)
            return self.population - len(blocked)
        return len(self.audience(allow, deny))


async def user_index(conn: AsyncConnection, tenant_id: UUID | str) -> UserIndex:
    t = str(tenant_id)
    rows = await (await conn.execute(
        """SELECT u.id AS uid, u.key AS ukey, u.display_name, k.key
             FROM principal u
             JOIN principal_closure c ON c.tenant_id = u.tenant_id AND c.member_id = u.id
             JOIN principal a ON a.id = c.ancestor_id AND a.state = 'active'
             CROSS JOIN LATERAL (SELECT a.key UNION SELECT al.key FROM principal_alias al
                                  WHERE al.principal_id = a.id AND al.key IS NOT NULL) k(key)
            WHERE u.tenant_id = %(t)s AND u.kind = 'user' AND u.state = 'active'
              AND NOT EXISTS (SELECT 1 FROM app_user s WHERE s.tenant_id = u.tenant_id AND s.kind = 'service'
                                 AND 'user:' || lower(s.email) = u.key)""", {"t": t})).fetchall()
    verified = {d.strip().lower() for d in (await (await conn.execute(
        "SELECT verified_domains FROM tenant WHERE id = %s", (t,))).fetchone() or {}).get("verified_domains") or []}
    ix = UserIndex()
    for r in rows:
        uid = r["uid"]
        if uid not in ix.users:
            email = r["ukey"].removeprefix("user:")
            ix.users[uid] = {"key": r["ukey"], "display_name": r["display_name"], "email": email}
            ix.by_key.setdefault("public", set()).add(uid)
            dom = email.rsplit("@", 1)[1].lower() if "@" in email else ""
            if dom and dom in verified:
                ix.by_key.setdefault(f"domain:{dom}", set()).add(uid)
        ix.by_key.setdefault(r["key"], set()).add(uid)
    return ix


async def principal_info(conn: AsyncConnection, tenant_id: UUID | str, keys: Iterable[str]) -> dict[str, dict]:
    """ACL key -> {kind, display_name, state, resolved, source} for keys a principal (or alias) answers to.
    `public` and `domain:` keys are special grants, resolved by definition."""
    keys = sorted(set(keys))
    if not keys:
        return {}
    rows = await (await conn.execute(
        """SELECT x.key, p.id, p.kind, p.display_name, p.state, p.source
             FROM unnest(%(k)s::text[]) AS x(key)
             LEFT JOIN LATERAL (
               SELECT q.* FROM (SELECT p.*, 0 AS o FROM principal p WHERE p.tenant_id = %(t)s AND p.key = x.key
                                UNION ALL
                                SELECT p.*, 1 FROM principal_alias a JOIN principal p ON p.id = a.principal_id
                                 WHERE a.tenant_id = %(t)s AND a.key = x.key) q ORDER BY q.o LIMIT 1) p ON true""",
        {"k": keys, "t": str(tenant_id)})).fetchall()
    out = {}
    for r in rows:
        special = r["key"] == "public" or r["key"].startswith("domain:")
        out[r["key"]] = {"principal_id": r["id"], "kind": r["kind"] or ("special" if special else None),
                         "display_name": r["display_name"], "state": r["state"],
                         "resolved": special or r["id"] is not None, "source": r["source"]}
    return out


def entry(key: str, info: dict, ix: UserIndex, effect: str) -> dict:
    i = info.get(key) or {}
    members = len(ix.holders(key))
    kind = i.get("kind") or ("group" if key.startswith("group:") else "user" if key.startswith("user:") else None)
    return {"key": key, "effect": effect, "kind": kind, "display_name": i.get("display_name"),
            "resolved": bool(i.get("resolved")), "reach": members,
            "broad": broad.classify(key, kind=kind, display_name=i.get("display_name"), members=members,
                                    population=ix.population) if effect == "allow" else None}


async def document(conn: AsyncConnection, doc_id: str) -> dict | None:
    return await (await conn.execute(
        """SELECT d.id AS doc_id, d.title, d.uri, d.connector_id, c.name AS connector_name, c.kind AS connector_kind,
                  d.deleted, d.acl_set_id, coalesce(s.allow, '{}') AS allow, coalesce(s.deny, '{}') AS deny
             FROM document d JOIN connector c ON c.id = d.connector_id
             LEFT JOIN acl_set s ON s.id = d.acl_set_id
            WHERE d.id = %s""", (doc_id,))).fetchone()


def doc_out(d: dict) -> dict:
    return {k: d[k] for k in ("doc_id", "title", "uri", "connector_id", "connector_name", "deleted", "acl_set_id")}


async def audience(conn: AsyncConnection, tenant_id: UUID | str, doc: dict, limit: int, offset: int) -> dict:
    ix = await user_index(conn, tenant_id)
    allow, deny = list(doc["allow"]), list(doc["deny"])
    info = await principal_info(conn, tenant_id, allow + deny)
    who = set() if doc["deleted"] or doc["acl_set_id"] is None else ix.audience(allow, deny)
    accounts = {r["e"] for r in await (await conn.execute(
        "SELECT lower(email) AS e FROM app_user WHERE kind = 'human'")).fetchall()}
    users = sorted((ix.users[u] for u in who), key=lambda u: u["key"])
    page = users[offset:offset + limit]
    pop = ix.population
    return {"document": doc_out(doc), "population": pop, "count": len(who),
            "ratio": round(len(who) / pop, 4) if pop else 0.0,
            "grants": [entry(k, info, ix, "allow") for k in allow] + [entry(k, info, ix, "deny") for k in deny],
            "users": [{"key": u["key"], "email": u["email"], "display_name": u["display_name"],
                       "has_account": u["email"].lower() in accounts} for u in page],
            "next_offset": offset + limit if offset + limit < len(users) else None}


def set_reasons(allow: list[str], deny: list[str], info: dict, ix: UserIndex) -> tuple[int, list[dict]]:
    """(reach, reasons) of one acl_set."""
    reach = ix.reach(allow, deny)
    reasons = []
    for k in allow:
        e = entry(k, info, ix, "allow")
        if e["broad"]:
            reasons.append({"kind": e["broad"], "key": k, "reach": e["reach"]})
    pop = ix.population
    if pop and reach / pop > broad.BROAD_RATIO:
        reasons.append({"kind": "broad_reach", "key": None, "reach": reach})
    return reach, reasons


async def overshared(conn: AsyncConnection, tenant_id: UUID | str, *, limit: int, offset: int,
                     connector_id: str | None = None, min_ratio: float | None = None,
                     sensitive_only: bool = False) -> dict:
    ix = await user_index(conn, tenant_id)
    pop = ix.population
    sets = await (await conn.execute(
        """SELECT s.id, s.allow, s.deny, count(*) AS docs FROM acl_set s
             JOIN document d ON d.acl_set_id = s.id AND NOT d.deleted
            WHERE (%(c)s::uuid IS NULL OR d.connector_id = %(c)s::uuid)
            GROUP BY s.id""", {"c": connector_id})).fetchall()
    info = await principal_info(conn, tenant_id, {k for s in sets for k in (*s["allow"], *s["deny"])})
    flagged: dict[int, tuple[int, list[dict]]] = {}
    total_docs = 0
    for s in sets:
        total_docs += s["docs"]
        reach, reasons = set_reasons(list(s["allow"]), list(s["deny"]), info, ix)
        if reasons:
            flagged[s["id"]] = (reach, reasons)
    docs = await (await conn.execute(
        """SELECT d.id AS doc_id, d.title, d.uri, d.acl_set_id, d.connector_id, c.name AS connector_name,
                  c.kind AS connector_kind, k.doc_type
             FROM document d JOIN connector c ON c.id = d.connector_id
             LEFT JOIN doc_card k ON k.tenant_id = d.tenant_id AND k.doc_id = d.id AND k.doc_type <> 'other'
            WHERE NOT d.deleted AND d.acl_set_id = ANY(%(s)s::bigint[])
              AND (%(c)s::uuid IS NULL OR d.connector_id = %(c)s::uuid)
            LIMIT %(n)s""", {"s": list(flagged), "c": connector_id, "n": MAX_FLAGGED_DOCS})).fetchall() \
        if flagged else []
    items, by_reason, sensitive_n = [], {}, 0
    for d in docs:
        reach, reasons = flagged[d["acl_set_id"]]
        ratio = round(reach / pop, 4) if pop else 0.0
        sig = broad.sensitivity(d["doc_type"], d["title"])
        for r in reasons:
            by_reason[r["kind"]] = by_reason.get(r["kind"], 0) + 1
        sensitive_n += bool(sig)
        items.append({"doc_id": d["doc_id"], "title": d["title"], "uri": d["uri"], "connector_id": d["connector_id"],
                      "connector_name": d["connector_name"], "connector_kind": d["connector_kind"],
                      "doc_type": d["doc_type"], "reach": reach, "ratio": ratio,
                      "score": broad.score(ratio, sig), "reasons": reasons, "sensitivity": sig,
                      "sensitive": bool(sig)})
    shown = [i for i in items if (not sensitive_only or i["sensitive"])
             and (min_ratio is None or i["ratio"] >= min_ratio)]
    shown.sort(key=lambda i: (-i["score"], -i["reach"], (i["title"] or "").lower(), i["doc_id"]))
    page = shown[offset:offset + limit]
    return {"population": pop,
            "threshold": {"ratio": broad.BROAD_RATIO, "large_group": broad.large_group_threshold(pop)},
            "summary": {"documents": total_docs, "flagged": len(items), "sensitive_flagged": sensitive_n,
                        "by_reason": by_reason},
            "total": len(shown), "items": page,
            "next_offset": offset + limit if offset + limit < len(shown) else None}
