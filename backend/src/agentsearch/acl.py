"""Principal sets and the authoritative (Postgres) access checks; acl_set visibility.

Visibility of a document for an effective principal set P is decided by its acl_set:
    (allow ∩ P ≠ ∅) ∧ (deny ∩ P = ∅)            deny wins over allow
P = the user's closure keys from the identity graph (identity.effective_keys, cached per identity epoch)
  ∪ {public} ∪ {domain:<d>} for human members of a verified domain.
Postgres reads filter with `visible_clause()`; OpenSearch filters on the set ids R(u) (`visible_set_ids`, cached
incrementally) and Postgres re-checks every hit (`readable_docs`), so a stale index can only narrow results.
"""
import time
from collections import OrderedDict
from collections.abc import Iterable
from uuid import UUID

from psycopg import AsyncConnection

from agentsearch import identity
from agentsearch.types import Principal

# Above this many visible sets the OpenSearch filter switches from set ids to principal terms (equivalent; the
# terms query limit is 65 536 and very long id lists cost more than principal terms).
MAX_SET_TERMS = 8192
SETS_TTL_S = 60.0  # full recompute of a cached R(u) after this long (catches sets committed out of id order)


def visible(allow: Iterable[str], deny: Iterable[str], principals: Iterable[str]) -> bool:
    """Reference semantics of an ACL for a principal set (the property test checks Postgres against this)."""
    p = set(principals)
    return bool(p & set(allow)) and not (p & set(deny))


def visible_clause(alias: str = "d") -> str:
    """SQL predicate: document `alias` is visible to the principal set bound to the one %s placeholder.
    The scalar subquery is an InitPlan: R(u) is computed once per statement."""
    return f"{alias}.acl_set_id = ANY((SELECT acl_visible_sets(%s::text[]))::bigint[])"


async def principals_for(conn: AsyncConnection, tenant_id: UUID, user_id: UUID) -> Principal:
    """Effective principal set of an account. The graph part is cached per identity epoch, so a membership
    change is visible on the next request; domain and role are read every time."""
    row = await (await conn.execute(
        """SELECT u.email, u.role, u.kind, t.verified_domains,
                  (SELECT epoch FROM identity_epoch e WHERE e.tenant_id = u.tenant_id) AS epoch
             FROM app_user u JOIN tenant t ON t.id = u.tenant_id WHERE u.id = %s""", (user_id,))).fetchone()
    if row is None:
        raise LookupError(f"user {user_id} not found")
    email = row["email"]
    active, keys = await identity.effective_keys(conn, tenant_id, email, int(row["epoch"] or 0))
    if not active:  # deprovisioned: grants nothing (its keys and sessions were revoked as well)
        ps: set[str] = set()
    else:
        ps = {"public", f"user:{email}", *keys}
        if (d := member_domain(email, row["kind"], row["verified_domains"] or [])):
            ps.add(f"domain:{d}")
    return Principal(tenant_id=tenant_id, user_id=user_id, email=email, principals=frozenset(ps),
                     role=row["role"], kind=row["kind"])


async def verified_domains(conn: AsyncConnection, tenant_id: UUID) -> list[str]:
    row = await (await conn.execute("SELECT verified_domains FROM tenant WHERE id = %s", (tenant_id,))).fetchone()
    return list(row["verified_domains"]) if row else []


def member_domain(email: str, kind: str, verified: Iterable[str]) -> str | None:
    """The `domain:<d>` grant (Drive "anyone at d") goes only to human members whose email domain the operator
    verified for this workspace: an outside address (a public mail provider, a partner) never inherits domain sharing, and service
    accounts never do. Exact domain match, no subdomains."""
    if kind != "human" or "@" not in email:
        return None
    d = email.rsplit("@", 1)[1].strip().lower()
    return d if d and d in {v.strip().lower() for v in verified} else None


async def readable_docs(conn: AsyncConnection, p: Principal, doc_ids: Iterable[str]) -> dict[str, int]:
    """doc_id -> current version, for docs that exist, are not deleted, and that p can read now."""
    ids = list(dict.fromkeys(doc_ids))
    if not ids or not p.principals:
        return {}
    rows = await (
        await conn.execute(
            f"SELECT d.id, d.version FROM document d WHERE d.id = ANY(%s) AND NOT d.deleted AND {visible_clause()}",
            (ids, sorted(p.principals)),
        )
    ).fetchall()
    return {r["id"]: r["version"] for r in rows}


# ------------------------------------------------------------------------------------------- R(u) for the index
# (tenant_id, principals) -> (computed_at, max_id, ids). acl_sets are immutable and ids increase, so a cached
# entry is topped up with the sets created since; a membership change gives a different principal set (new key).
_sets_cache: OrderedDict[tuple[str, frozenset[str]], tuple[float, int, frozenset[int]]] = OrderedDict()
_SETS_CACHE_MAX = 2048


async def visible_set_ids(conn: AsyncConnection, p: Principal) -> frozenset[int]:
    if not p.principals:
        return frozenset()
    ck = (str(p.tenant_id), p.principals)
    now = time.monotonic()
    hit = _sets_cache.get(ck)
    since = hit[1] if hit is not None and now - hit[0] < SETS_TTL_S else None
    ps = sorted(p.principals)
    row = await (await conn.execute(  # one statement, one snapshot: the watermark matches the ids read
        """SELECT (SELECT coalesce(max(id), 0) FROM acl_set) AS mx,
                  ARRAY(SELECT s.id FROM acl_set s WHERE s.allow && %s::text[] AND NOT (s.deny && %s::text[])
                          AND (%s::bigint IS NULL OR s.id > %s::bigint)) AS ids""",
        (ps, ps, since, since))).fetchone()
    new, mx = set(row["ids"]), int(row["mx"])
    ids = (hit[2] | new) if since is not None else frozenset(new)
    _sets_cache[ck] = (hit[0] if since is not None else now, max(mx, since or 0), frozenset(ids))
    _sets_cache.move_to_end(ck)
    while len(_sets_cache) > _SETS_CACHE_MAX:
        _sets_cache.popitem(last=False)
    return frozenset(ids)


def index_filter(p: Principal, set_ids: frozenset[int]) -> dict:
    """OpenSearch bool clause restricting chunks to what p may see (Postgres re-checks every hit).
    - set ids R(u) when short; chunks projected before acl_set existed (no `acl_set` field) fall back to their
      principal list, which had no deny entries;
    - principal terms with the deny list as must_not when R(u) is long (same semantics)."""
    principals = sorted(p.principals)
    if len(set_ids) > MAX_SET_TERMS:
        return {"bool": {"filter": [{"terms": {"acl": principals}}],
                         "must_not": [{"terms": {"acl_deny": principals}}]}}
    return {"bool": {"minimum_should_match": 1, "should": [
        {"terms": {"acl_set": [str(i) for i in sorted(set_ids)]}},
        {"bool": {"must_not": [{"exists": {"field": "acl_set"}}], "filter": [{"terms": {"acl": principals}}]}},
    ]}}
