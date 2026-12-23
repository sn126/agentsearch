"""Release gate: acl_set visibility ≡ raw ACL evaluation.

A seeded property test: random identity graphs (users, nested groups incl. cycles, alias keys, inactive users,
unknown principals) and random documents with allow and deny entries. For every user the Postgres paths must
agree exactly with a pure-Python evaluation of the raw ACL over a BFS of the raw edges:
  - acl.principals_for (materialised closure + epoch cache) == reference principal set;
  - acl.readable_docs (the visible_clause predicate) == reference visible documents;
  - acl.visible_set_ids (R(u), the OpenSearch filter input, cached incrementally) selects exactly those docs;
  - the incrementally maintained closure equals a full rebuild;
and, for a sample of examples, the real recall path of every configured chunk index (the Postgres chunk_index
SQL predicate and the OpenSearch filter) over projected chunks returns the same documents.
Then random mutations (edges added and removed, groups deleted, users deactivated, ACLs rewritten) and the
same checks again, so cache invalidation and incremental maintenance are exercised.

AS_ACL_PROPERTY_EXAMPLES (default 120) and AS_ACL_PROPERTY_SEED select the run; a failure prints the seed.
"""
import os
import random
import uuid

import pytest
from projector_support import visible_in_index

from agentsearch import acl, db, identity, index
from agentsearch.config import settings
from agentsearch.index.mappings import ensure_indices, os_client
from agentsearch.projector import run_once

pytestmark = pytest.mark.integration

EXAMPLES = int(os.environ.get("AS_ACL_PROPERTY_EXAMPLES", "120"))
SEED = int(os.environ.get("AS_ACL_PROPERTY_SEED", "20261216"))
OS_EVERY = 10  # every Nth example also checks the real chunk index recall (every configured backend)
DOMAIN = "p.test"


class World:
    """The raw model: keys, edges (group_key, member_key), aliases, inactive users, doc ACLs."""

    def __init__(self, rnd: random.Random):
        self.rnd = rnd
        self.users = [f"user:u{i}@{DOMAIN}" for i in range(rnd.randint(2, 7))]
        self.groups = [f"group:g{i}" for i in range(rnd.randint(1, 8))]
        self.aliases = {g: f"group:alias-{g[6:]}" for g in self.groups if rnd.random() < 0.25}
        self.edges: set[tuple[str, str]] = set()
        for g in self.groups:
            for m in self.users + self.groups:
                if m != g and rnd.random() < (0.3 if m.startswith("user:") else 0.2):
                    self.edges.add((g, m))
        self.inactive: set[str] = set()
        self.verified = rnd.random() < 0.5
        self.docs: dict[str, tuple[set[str], set[str]]] = {}
        for i in range(rnd.randint(4, 12)):
            self.docs[f"d{i}"] = self.random_acl()

    def random_acl(self) -> tuple[set[str], set[str]]:
        r = self.rnd
        pool = self.users + self.groups + list(self.aliases.values()) + \
            ["public", f"domain:{DOMAIN}", "group:ghost", f"user:nobody@{DOMAIN}"]
        allow = {k for k in pool if r.random() < 0.18}
        deny = {k for k in pool if r.random() < 0.12} if r.random() < 0.6 else set()
        return allow, deny

    def principals(self, user: str) -> set[str]:
        if user in self.inactive:
            return set()
        seen, stack = {user}, [user]
        while stack:
            m = stack.pop()
            for g, mm in self.edges:
                if mm == m and g not in seen:
                    seen.add(g)
                    stack.append(g)
        keys = set(seen) | {self.aliases[g] for g in seen if g in self.aliases} | {"public"}
        if self.verified:
            keys.add(f"domain:{DOMAIN}")
        return keys

    def visible_docs(self, user: str) -> set[str]:
        p = self.principals(user)
        return {d for d, (a, dn) in self.docs.items() if acl.visible(a, dn, p)}


async def _load(tid: str, cid: str, w: World) -> dict[str, uuid.UUID]:
    """Write the world through the product's own paths; returns user key -> app_user id."""
    async with db.system_conn() as conn:
        await conn.execute("UPDATE tenant SET verified_domains = %s WHERE id = %s",
                           ([DOMAIN] if w.verified else [], tid))
    users: dict[str, uuid.UUID] = {}
    async with db.tenant_conn(tid) as conn:
        for u in w.users:
            r = await (await conn.execute(
                "INSERT INTO app_user (tenant_id, email) VALUES (%s, %s) RETURNING id", (tid, u[5:]))).fetchone()
            users[u] = r["id"]
        for g in w.groups:
            pid = await identity.ensure(conn, tid, g, "group", "google")
            if g in w.aliases:
                await identity.set_alias(conn, tid, pid, "google", f"id-{g}", w.aliases[g])
        for g, m in sorted(w.edges):
            gp = await identity.find(conn, tid, g)
            mp = await identity.find(conn, tid, m)
            await identity.add_member(conn, tid, gp["id"], mp["id"], w.rnd.choice(["google", "scim", "entra"]))
        for d, (allow, deny) in w.docs.items():
            await _put_doc(conn, tid, cid, d, allow, deny, first=True)
    return users


async def _put_doc(conn, tid, cid, key, allow, deny, first=False):
    did = f"{cid}:{key}"
    if first:
        await conn.execute(
            "INSERT INTO document (tenant_id, id, connector_id, source_id, title, version, content_hash) "
            "VALUES (%s, %s, %s, %s, %s, 1, 'h')", (tid, did, cid, key, f"Doc {key}"))
        await conn.execute(
            "INSERT INTO chunk (tenant_id, doc_id, doc_version, ordinal, chunk_id, text, embedding) "
            "VALUES (%s, %s, 1, 0, %s, %s, %s)", (tid, did, f"{did}#1#0", f"property {key}", [0.0] * 383 + [1.0]))
    else:
        await conn.execute("DELETE FROM document_acl WHERE doc_id = %s", (did,))
    for p in allow - deny:
        await conn.execute("INSERT INTO document_acl (tenant_id, doc_id, principal) VALUES (%s, %s, %s)",
                           (tid, did, p))
    for p in deny:
        await conn.execute("INSERT INTO document_acl (tenant_id, doc_id, principal, effect) "
                           "VALUES (%s, %s, %s, 'deny')", (tid, did, p))


async def _mutate(tid: str, cid: str, w: World) -> None:
    r = w.rnd
    async with db.tenant_conn(tid) as conn:
        for g, m in sorted(w.edges):
            if r.random() < 0.25:  # drop every source's copy of the edge
                await conn.execute(
                    "DELETE FROM principal_membership e USING principal pg, principal pm WHERE e.group_id = pg.id "
                    "AND e.member_id = pm.id AND pg.key = %s AND pm.key = %s", (g, m))
                w.edges.discard((g, m))
        for _ in range(r.randint(0, 4)):
            g = r.choice(w.groups)
            m = r.choice(w.users + w.groups)
            if m != g and (g, m) not in w.edges:
                gp, mp = await identity.find(conn, tid, g), await identity.find(conn, tid, m)
                await identity.add_member(conn, tid, gp["id"], mp["id"], "scim")
                w.edges.add((g, m))
        if len(w.groups) > 1 and r.random() < 0.3:  # delete a group principal (cascades its edges and alias)
            g = r.choice(w.groups)
            await conn.execute("DELETE FROM principal WHERE key = %s", (g,))
            w.groups.remove(g)
            w.edges = {(a, b) for a, b in w.edges if g not in (a, b)}
            w.aliases.pop(g, None)
        if r.random() < 0.3:  # deprovision a user
            u = r.choice(w.users)
            p = await identity.find(conn, tid, u)
            await identity.deactivate_user(conn, tid, p["id"])
            w.inactive.add(u)
        for d in list(w.docs):
            if r.random() < 0.3:
                w.docs[d] = w.random_acl()
                await _put_doc(conn, tid, cid, d, *w.docs[d])


async def _os_docs(p, set_ids) -> set[str]:
    from agentsearch.retrieval.search import _filter
    res = await os_client().search(index=settings().chunks_index, body={
        "size": 200, "_source": ["doc_id"], "query": {"bool": {"filter": _filter(p, None, set_ids)}}})
    return {h["_source"]["doc_id"].split(":", 1)[1] for h in res["hits"]["hits"]}


async def _check(tid: str, cid: str, w: World, users: dict, use_os: bool, label: str) -> int:
    async with db.tenant_conn(tid) as conn:
        before = {(r["member_id"], r["ancestor_id"]) for r in await (await conn.execute(
            "SELECT member_id, ancestor_id FROM principal_closure")).fetchall()}
        await conn.execute("SELECT closure_rebuild(%s)", (tid,))
        after = {(r["member_id"], r["ancestor_id"]) for r in await (await conn.execute(
            "SELECT member_id, ancestor_id FROM principal_closure")).fetchall()}
        assert before == after, f"{label}: incremental closure differs from a full rebuild"
        set_of = {r["source_id"]: r["acl_set_id"] for r in await (await conn.execute(
            "SELECT source_id, acl_set_id FROM document")).fetchall()}
    if use_os:
        while await run_once(tenant_id=tid) > 0:
            pass
    checks = 0
    for u, uid in users.items():
        async with db.tenant_conn(tid) as conn:
            p = await acl.principals_for(conn, uuid.UUID(tid), uid)
            want_p = w.principals(u)
            got_p = set(p.principals) - ({f"user:{u[5:]}"} if u in w.inactive else set())
            assert got_p == want_p, f"{label} {u}: principals {sorted(got_p)} != reference {sorted(want_p)}"
            want = w.visible_docs(u)
            got = {k.split(":", 1)[1] for k in await acl.readable_docs(conn, p, [f"{cid}:{d}" for d in w.docs])}
            assert got == want, f"{label} {u}: Postgres visible {sorted(got)} != reference {sorted(want)}"
            sets = await acl.visible_set_ids(conn, p)
            via_sets = {d for d, s in set_of.items() if s is not None and s in sets}
            assert via_sets == want, f"{label} {u}: R(u) selects {sorted(via_sets)} != reference {sorted(want)}"
        if use_os:
            got_os = await _os_docs(p, sets) if "opensearch" in index.writer_names() else want
            assert got_os == want, f"{label} {u}: OpenSearch filter {sorted(got_os)} != reference {sorted(want)}"
            for backend in index.writer_names():
                got_ix = {k.split(":", 1)[1] for k in await visible_in_index(p, backend)}
                assert got_ix == want, f"{label} {u}: {backend} recall {sorted(got_ix)} != reference {sorted(want)}"
        checks += 1
    return checks


async def test_acl_set_visibility_equals_raw_acl(tenant_factory):
    if "opensearch" in index.configured():
        await ensure_indices()
    info = await tenant_factory(f"owner@{DOMAIN}", [])
    tid = info["tenant_id"]
    rnd = random.Random(SEED)
    checks = os_examples = 0
    try:
        for i in range(EXAMPLES):
            ex_seed = rnd.randrange(2**32)
            w = World(random.Random(ex_seed))
            async with db.tenant_conn(tid) as conn:
                await conn.execute("DELETE FROM connector")  # cascades documents, ACL rows, chunks
                await conn.execute("DELETE FROM app_user WHERE email <> %s", (f"owner@{DOMAIN}",))
                await conn.execute("DELETE FROM principal WHERE key <> %s", (f"user:owner@{DOMAIN}",))
                cid = (await (await conn.execute(
                    "INSERT INTO connector (tenant_id, kind, name) VALUES (%s, 'files', 'prop') RETURNING id",
                    (tid,))).fetchone())["id"]
            for ix in index.writers():
                await ix.drop_tenant(tid)
            use_os = i % OS_EVERY == 0
            os_examples += use_os
            users = await _load(tid, cid, w)
            label = f"seed={SEED} example={i} example_seed={ex_seed}"
            checks += await _check(tid, cid, w, users, use_os, label + " (initial)")
            for step in range(2):
                await _mutate(tid, cid, w)
                checks += await _check(tid, cid, w, users, use_os, f"{label} (mutation {step + 1})")
    finally:
        for ix in index.writers():
            await ix.drop_tenant(tid)
    print(f"acl property: {EXAMPLES} examples x 3 states, {checks} user checks, {os_examples} with index recall "
          f"({', '.join(index.writer_names())})")
    assert checks >= EXAMPLES * 3 * 2
