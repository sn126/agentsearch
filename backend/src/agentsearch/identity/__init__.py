"""Identity graph: principals, per-source aliases, nested memberships
and the materialised closure, all in Postgres (migration 0030).

Keys are the ACL strings documents carry: `user:<email>`, `group:<email or name>`, `group:entra:<object id>`.
A user's effective key set is the keys (and alias keys) of every active principal in its closure; `acl.py` adds
`public` and the verified `domain:` grant and evaluates acl_sets against it.

Writers: the legacy flat `group_membership` is mirrored by a trigger (source 'local'); SCIM (agentsearch.ee.scim,
source 'scim') and the directory pulls (identity.directory, sources 'google' / 'entra') use the functions here.
An edge exists while any source asserts it; each source only ever removes its own edges.
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterable
from uuid import UUID

from psycopg import AsyncConnection

SOURCES = ("local", "scim", "google", "entra", "okta", "generic")
_CACHE_MAX = 4096
# (tenant_id, user key) -> (epoch, active, keys). Valid while identity_epoch is unchanged (bumped by triggers on
# every membership, principal state/key and alias change).
_keys_cache: OrderedDict[tuple[str, str], tuple[int, bool, frozenset[str]]] = OrderedDict()


def user_key(email: str) -> str:
    return f"user:{email.strip().lower()}"


def clear_cache() -> None:
    _keys_cache.clear()


async def epoch(conn: AsyncConnection, tenant_id: UUID | str) -> int:
    row = await (await conn.execute(
        "SELECT epoch FROM identity_epoch WHERE tenant_id = %s", (str(tenant_id),))).fetchone()
    return int(row["epoch"]) if row else 0


async def effective_keys(conn: AsyncConnection, tenant_id: UUID | str, email: str,
                         current_epoch: int | None = None) -> tuple[bool, frozenset[str]]:
    """(active, keys) for the user principal of `email`: its own key and the keys and alias keys of every active
    ancestor in the closure. A user unknown to the graph is active with just its own key."""
    k = user_key(email)
    ck = (str(tenant_id), k)
    ep = await epoch(conn, tenant_id) if current_epoch is None else current_epoch
    hit = _keys_cache.get(ck)
    if hit is not None and hit[0] == ep:
        _keys_cache.move_to_end(ck)
        return hit[1], hit[2]
    me = await (await conn.execute(
        """SELECT p.id, p.state FROM principal p WHERE p.tenant_id = %(t)s AND p.key = %(k)s AND p.kind <> 'group'
           UNION ALL
           SELECT p.id, p.state FROM principal_alias a JOIN principal p ON p.id = a.principal_id
            WHERE a.tenant_id = %(t)s AND a.key = %(k)s AND p.kind <> 'group'
           LIMIT 1""", {"t": str(tenant_id), "k": k})).fetchone()
    if me is None:
        active, keys = True, frozenset({k})
    elif me["state"] != "active":
        active, keys = False, frozenset()
    else:
        rows = await (await conn.execute(
            """SELECT p.key, a.key AS alias FROM principal_closure c
                 JOIN principal p ON p.id = c.ancestor_id AND p.state = 'active'
                 LEFT JOIN principal_alias a ON a.principal_id = p.id AND a.key IS NOT NULL
                WHERE c.tenant_id = %s AND c.member_id = %s""", (str(tenant_id), me["id"]))).fetchall()
        active = True
        keys = frozenset({k} | {r["key"] for r in rows} | {r["alias"] for r in rows if r["alias"]})
    _keys_cache[ck] = (ep, active, keys)
    _keys_cache.move_to_end(ck)
    while len(_keys_cache) > _CACHE_MAX:
        _keys_cache.popitem(last=False)
    return active, keys


# ------------------------------------------------------------------------------------------------ writes
async def find(conn: AsyncConnection, tenant_id: UUID | str, key: str) -> dict | None:
    """The principal whose key or alias key is `key`."""
    return await (await conn.execute(
        """SELECT p.* FROM principal p WHERE p.tenant_id = %(t)s AND p.key = %(k)s
           UNION ALL
           SELECT p.* FROM principal_alias a JOIN principal p ON p.id = a.principal_id
            WHERE a.tenant_id = %(t)s AND a.key = %(k)s
           LIMIT 1""", {"t": str(tenant_id), "k": key})).fetchone()


async def find_alias(conn: AsyncConnection, tenant_id: UUID | str, source: str, external_id: str) -> dict | None:
    return await (await conn.execute(
        """SELECT p.* FROM principal_alias a JOIN principal p ON p.id = a.principal_id
            WHERE a.tenant_id = %s AND a.source = %s AND a.external_id = %s""",
        (str(tenant_id), source, external_id))).fetchone()


async def find_alias_of(conn: AsyncConnection, principal_id: int, source: str) -> str | None:
    """The principal's external id at `source`, if it has one."""
    row = await (await conn.execute(
        "SELECT external_id FROM principal_alias WHERE principal_id = %s AND source = %s LIMIT 1",
        (principal_id, source))).fetchone()
    return row["external_id"] if row else None


async def ensure(conn: AsyncConnection, tenant_id: UUID | str, key: str, kind: str, source: str, *,
                 display_name: str | None = None, attrs: dict | None = None, state: str | None = None) -> int:
    """Upsert the principal for `key` (or the one that has `key` as alias); returns its id. Updates the display
    name, attrs and state when given. An 'external' placeholder is upgraded when a directory later knows the kind."""
    from psycopg.types.json import Jsonb

    row = await find(conn, tenant_id, key)
    if row is None:
        row = await (await conn.execute(
            """INSERT INTO principal (tenant_id, kind, key, source, display_name, attrs, state)
               VALUES (%s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (tenant_id, key) DO UPDATE SET updated_at = now() RETURNING *""",
            (str(tenant_id), kind, key, source, display_name, Jsonb(attrs or {}), state or "active"))).fetchone()
        return row["id"]
    sets, params = [], []
    if row["kind"] == "external" and kind != "external":
        sets.append("kind = %s")
        params.append(kind)
    if display_name is not None and display_name != row["display_name"]:
        sets.append("display_name = %s")
        params.append(display_name)
    if attrs is not None:
        sets.append("attrs = %s")
        params.append(Jsonb(attrs))
    if state is not None and state != row["state"]:
        sets.append("state = %s")
        params.append(state)
    if sets:
        await conn.execute(f"UPDATE principal SET {', '.join(sets)}, updated_at = now() WHERE id = %s",
                           (*params, row["id"]))
    return row["id"]


async def adopt_user(conn: AsyncConnection, tenant_id: UUID | str, key: str, alias_keys: Iterable[str],
                     source: str, display_name: str | None = None) -> int:
    """The principal for a directory user keyed `key` (e.g. user:<UPN>). If none exists yet but the person
    already has one under another address (an account created at sign-in as user:<mail>) that no identity of
    this source owns, that principal is re-keyed and its old key becomes an alias, so the account, its local
    groups and the directory memberships are one principal."""
    if await find(conn, tenant_id, key) is None:
        for k in alias_keys:
            p = await find(conn, tenant_id, k)
            if p is not None and p["kind"] != "group" and await find_alias_of(conn, p["id"], source) is None:
                await conn.execute("UPDATE principal SET key = %s, updated_at = now() WHERE id = %s",
                                   (key, p["id"]))
                break
    return await ensure(conn, tenant_id, key, "user", source, display_name=display_name)


async def set_alias(conn: AsyncConnection, tenant_id: UUID | str, principal_id: int, source: str,
                    external_id: str, key: str | None = None) -> None:
    """Map (source, external_id) to the principal; `key` is an extra ACL key the principal answers to. A key
    already owned by another principal is not taken over (it is dropped, which narrows, never widens)."""
    if key is not None:
        owner = await find(conn, tenant_id, key)
        if owner is not None and owner["id"] != principal_id:
            key = None
    await conn.execute(
        """INSERT INTO principal_alias (tenant_id, principal_id, source, external_id, key) VALUES (%s, %s, %s, %s, %s)
           ON CONFLICT (tenant_id, source, external_id) DO UPDATE SET principal_id = EXCLUDED.principal_id,
             key = EXCLUDED.key
           WHERE (principal_alias.principal_id, principal_alias.key) IS DISTINCT FROM
                 (EXCLUDED.principal_id, EXCLUDED.key)""",
        (str(tenant_id), principal_id, source, external_id, key))


async def add_member(conn: AsyncConnection, tenant_id: UUID | str, group_id: int, member_id: int,
                     source: str) -> bool:
    if group_id == member_id:
        return False
    cur = await conn.execute(
        "INSERT INTO principal_membership (tenant_id, group_id, member_id, source) VALUES (%s, %s, %s, %s) "
        "ON CONFLICT DO NOTHING", (str(tenant_id), group_id, member_id, source))
    return cur.rowcount == 1


async def remove_member(conn: AsyncConnection, tenant_id: UUID | str, group_id: int, member_id: int,
                        source: str) -> bool:
    cur = await conn.execute(
        "DELETE FROM principal_membership WHERE tenant_id = %s AND group_id = %s AND member_id = %s AND source = %s",
        (str(tenant_id), group_id, member_id, source))
    return cur.rowcount > 0


async def members(conn: AsyncConnection, tenant_id: UUID | str, group_id: int, source: str | None = None) -> set[int]:
    rows = await (await conn.execute(
        "SELECT member_id FROM principal_membership WHERE tenant_id = %s AND group_id = %s "
        "AND (%s::text IS NULL OR source = %s)", (str(tenant_id), group_id, source, source))).fetchall()
    return {r["member_id"] for r in rows}


async def replace_members(conn: AsyncConnection, tenant_id: UUID | str, group_id: int, member_ids: Iterable[int],
                          source: str) -> tuple[int, int]:
    """Make `source`'s edges into the group exactly `member_ids`. Returns (added, removed)."""
    want = {m for m in member_ids if m != group_id}
    have = await members(conn, tenant_id, group_id, source)
    for m in sorted(have - want):
        await remove_member(conn, tenant_id, group_id, m, source)
    for m in sorted(want - have):
        await add_member(conn, tenant_id, group_id, m, source)
    return len(want - have), len(have - want)


async def deactivate_user(conn: AsyncConnection, tenant_id: UUID | str, principal_id: int) -> int:
    """Deprovisioning: the principal stops granting anything and every API key and session of the matching
    account is revoked now. Returns the number of keys revoked. api_key has no RLS: tenant_id is filtered here."""
    await conn.execute("UPDATE principal SET state = 'inactive', updated_at = now() WHERE id = %s", (principal_id,))
    keys = await (await conn.execute(
        """SELECT key FROM principal WHERE id = %(p)s
           UNION SELECT key FROM principal_alias WHERE principal_id = %(p)s AND key IS NOT NULL""",
        {"p": principal_id})).fetchall()
    emails = [r["key"][5:] for r in keys if r["key"].startswith("user:")]
    if not emails:
        return 0
    cur = await conn.execute(
        """UPDATE api_key k SET revoked_at = now() FROM app_user u
            WHERE k.tenant_id = %s AND u.tenant_id = k.tenant_id AND u.id = k.user_id
              AND lower(u.email) = ANY(%s) AND k.revoked_at IS NULL""", (str(tenant_id), emails))
    return cur.rowcount


async def is_deactivated(conn: AsyncConnection, tenant_id: UUID | str, email: str) -> bool:
    row = await find(conn, tenant_id, user_key(email))
    return row is not None and row["kind"] != "group" and row["state"] != "active"


async def nest(conn: AsyncConnection, tenant_id: UUID | str, child_key: str, parent_key: str,
               source: str = "local") -> bool:
    """Make group `child_key` (or user) a member of group `parent_key`, creating either group if needed."""
    child_kind = "user" if child_key.startswith("user:") else "group"
    c = await ensure(conn, tenant_id, child_key, child_kind, source)
    g = await ensure(conn, tenant_id, parent_key, "group", source)
    return await add_member(conn, tenant_id, g, c, source)


async def unresolved_keys(conn: AsyncConnection, tenant_id: UUID | str) -> list[dict]:
    """user:/group: keys that live documents' ACLs reference but no principal or alias answers to. They grant
    nothing until a directory or sign-in creates the principal (narrows, never widens). Admin report."""
    rows = await (await conn.execute(
        """WITH refs AS (
             SELECT k.key, k.effect, count(DISTINCT d.id) AS docs
               FROM document d JOIN acl_set s ON s.id = d.acl_set_id
               CROSS JOIN LATERAL (SELECT unnest(s.allow) AS key, 'allow' AS effect
                                   UNION ALL SELECT unnest(s.deny), 'deny') k
              WHERE d.tenant_id = %(t)s AND NOT d.deleted
              GROUP BY k.key, k.effect)
           SELECT r.key, r.effect, r.docs FROM refs r
            WHERE (r.key LIKE 'user:%%' OR r.key LIKE 'group:%%')
              AND NOT EXISTS (SELECT 1 FROM principal p WHERE p.tenant_id = %(t)s AND p.key = r.key)
              AND NOT EXISTS (SELECT 1 FROM principal_alias a WHERE a.tenant_id = %(t)s AND a.key = r.key)
            ORDER BY r.docs DESC, r.key""", {"t": str(tenant_id)})).fetchall()
    return [dict(r) for r in rows]
