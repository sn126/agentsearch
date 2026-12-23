"""Audit hash chain (migration 0051): chained on insert, independent verifier, tamper detection, redaction that keeps
the chain verifiable (the erasure contract), retention pruning, anchors, admin event coverage."""
import asyncio
import json
import uuid

import psycopg
import pytest

from agentsearch import audit, audit_chain, db
from agentsearch.types import Principal
from agentsearch.workflows import audit_anchor, audit_retention

from .conftest import bearer

pytestmark = pytest.mark.integration


async def put(tid, uid, n=1, **kw):
    p = Principal(tenant_id=tid, user_id=uid, email="x@sec.test", principals=frozenset())
    out = []
    async with db.tenant_conn(tid) as conn:
        for i in range(n):
            out.append(await audit.record(conn, tid, "role_changed", actor=p, target_type="user", target_id=uid,
                                          details={"i": i, "unicode": "Zoë ✓", **kw}, query=f"q{i}",
                                          doc_ids=[f"d{i}", "dé"]))
    return out


async def raw(sql, *args):
    """As the table owner, with the guard triggers off: what an attacker with database access could do."""
    async with db.system_conn() as conn:
        await conn.execute("ALTER TABLE access_log DISABLE TRIGGER USER")
        try:
            await conn.execute(sql, args)
        finally:
            await conn.execute("ALTER TABLE access_log ENABLE TRIGGER USER")


async def verify(tid):
    await audit.drain()
    return await audit_chain.verify(tid)


async def test_chain_is_contiguous_and_verifies(roles):
    tid, uid = roles["tid"], roles["ids"]["admin"]
    rows = await put(tid, uid, 5)
    rep = await verify(tid)
    assert rep.ok, rep.problems
    assert [r["seq"] for r in rows] == list(range(rows[0]["seq"], rows[0]["seq"] + 5))
    async with db.system_conn() as conn:
        first = await (await conn.execute("SELECT prev_hash FROM access_log WHERE tenant_id = %s AND seq = 1",
                                          (tid,))).fetchone()
    assert first["prev_hash"] == audit_chain.genesis(tid)


async def test_concurrent_writers_keep_one_chain(roles):
    tid, uid = roles["tid"], roles["ids"]["admin"]
    await asyncio.gather(*(put(tid, uid, 3) for _ in range(8)))
    rep = await verify(tid)
    assert rep.ok, rep.problems
    assert rep.rows >= 24


@pytest.mark.parametrize("attack, expect", [
    ("UPDATE access_log SET query = 'nothing to see' WHERE tenant_id = %s AND seq = 2", "payload altered"),
    ("UPDATE access_log SET action = 'search' WHERE tenant_id = %s AND seq = 2", "entry_hash mismatch"),
    ("UPDATE access_log SET at = at - interval '1 day' WHERE tenant_id = %s AND seq = 2", "entry_hash mismatch"),
    ("DELETE FROM access_log WHERE tenant_id = %s AND seq = 3", "seq gap"),
    ("UPDATE access_log SET details = '{\"i\": 99}' WHERE tenant_id = %s AND seq = 4", "payload altered"),
])
async def test_tampering_is_detected(roles, attack, expect):
    tid, uid = roles["tid"], roles["ids"]["admin"]
    await put(tid, uid, 5)
    assert (await verify(tid)).ok
    await raw(attack, tid)
    rep = await verify(tid)
    assert not rep.ok and any(expect in p for p in rep.problems), rep.problems


async def test_tail_truncation_and_rehash_are_detected(roles):
    tid, uid = roles["tid"], roles["ids"]["admin"]
    await put(tid, uid, 4)
    await raw("DELETE FROM access_log WHERE tenant_id = %s AND seq = (SELECT max(seq) FROM access_log "
              "WHERE tenant_id = %s)", tid, tid)
    rep = await verify(tid)
    assert not rep.ok and any("tail deleted" in p for p in rep.problems)


async def test_full_rewrite_is_caught_by_an_external_anchor(roles):
    tid, uid = roles["tid"], roles["ids"]["admin"]
    await put(tid, uid, 3)
    async with db.system_conn() as conn:
        head = await (await conn.execute("SELECT seq, head_hash FROM audit_chain_head WHERE tenant_id = %s",
                                         (tid,))).fetchone()
    # an attacker recomputes the whole chain after changing a row (the DB functions make that easy) ...
    await raw("UPDATE access_log SET query = 'rewritten' WHERE tenant_id = %s AND seq = 1", tid)
    async with db.system_conn() as conn:
        await conn.execute("ALTER TABLE access_log DISABLE TRIGGER USER")
        rows = await (await conn.execute("SELECT * FROM access_log WHERE tenant_id = %s ORDER BY seq",
                                         (tid,))).fetchall()
        prev = audit_chain.genesis(tid)
        for r in rows:
            await conn.execute(
                "UPDATE access_log a SET prev_hash = %s, payload_hash = audit_payload_hash(a) WHERE id = %s",
                (prev, r["id"]))
            await conn.execute("UPDATE access_log a SET entry_hash = audit_entry_hash(a) WHERE id = %s", (r["id"],))
            prev = (await (await conn.execute("SELECT entry_hash FROM access_log WHERE id = %s",
                                              (r["id"],))).fetchone())["entry_hash"]
        await conn.execute("UPDATE audit_chain_head SET head_hash = %s WHERE tenant_id = %s", (prev, tid))
        await conn.execute("ALTER TABLE access_log ENABLE TRIGGER USER")
    assert (await verify(tid)).ok  # internally consistent again ...
    rep = await audit_chain.verify(tid, anchors=[(head["seq"], head["head_hash"])])
    assert not rep.ok and any("anchor" in p for p in rep.problems)  # ... but not against the exported anchor


async def test_redaction_keeps_the_chain(roles):
    """The erasure contract: payload columns rewritten in place by the system role; redacted_at is set by
    the trigger; the verifier checks links, not content, for that row."""
    tid, uid = roles["tid"], roles["ids"]["admin"]
    rows = await put(tid, uid, 3)
    async with db.system_conn() as conn:
        await conn.execute(
            "UPDATE access_log SET query = NULL, actor_email = 'erased:abc', actor_label = 'erased:abc', "
            "doc_ids = ARRAY['erased:def'], redaction_reason = 'dsar' WHERE id = %s", (rows[1]["id"],))
        r = await (await conn.execute("SELECT redacted_at, query FROM access_log WHERE id = %s",
                                      (rows[1]["id"],))).fetchone()
    assert r["redacted_at"] is not None and r["query"] is None
    rep = await verify(tid)
    assert rep.ok and rep.redacted == 1, rep.problems
    # the skeleton stays immutable even for the system role
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        async with db.system_conn() as conn:
            await conn.execute("UPDATE access_log SET action = 'search' WHERE id = %s", (rows[0]["id"],))
    # and the application role can neither update nor delete
    for sql in ("UPDATE access_log SET query = 'x' WHERE id = %s", "DELETE FROM access_log WHERE id = %s"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            async with db.tenant_conn(tid) as conn:
                await conn.execute(sql, (rows[0]["id"],))


async def test_retention_pruning_moves_the_anchor(roles):
    tid, uid = roles["tid"], roles["ids"]["admin"]
    await put(tid, uid, 4)
    async with db.system_conn() as conn:
        await conn.execute("ALTER TABLE access_log DISABLE TRIGGER access_log_guard_update")
        await conn.execute("UPDATE access_log SET at = now() - interval '400 days' WHERE tenant_id = %s AND seq <= 2",
                           (tid,))
        await conn.execute("ALTER TABLE access_log ENABLE TRIGGER access_log_guard_update")
    # `at` is part of the skeleton, so back-dating breaks the hash; recompute it as if written then
    async with db.system_conn() as conn:
        await conn.execute("ALTER TABLE access_log DISABLE TRIGGER USER")
        rows = await (await conn.execute("SELECT id FROM access_log WHERE tenant_id = %s ORDER BY seq",
                                         (tid,))).fetchall()
        prev = audit_chain.genesis(tid)
        for r in rows:
            await conn.execute("UPDATE access_log a SET prev_hash = %s WHERE id = %s", (prev, r["id"]))
            await conn.execute("UPDATE access_log a SET entry_hash = audit_entry_hash(a) WHERE id = %s", (r["id"],))
            prev = (await (await conn.execute("SELECT entry_hash FROM access_log WHERE id = %s",
                                              (r["id"],))).fetchone())["entry_hash"]
        await conn.execute("UPDATE audit_chain_head SET head_hash = %s WHERE tenant_id = %s", (prev, tid))
        await conn.execute("ALTER TABLE access_log ENABLE TRIGGER USER")
    assert (await verify(tid)).ok
    assert await audit_retention.purge_access_log(365) >= 2
    rep = await verify(tid)
    assert rep.ok and rep.pruned_seq >= 2 and rep.first_seq == rep.pruned_seq + 1, rep.problems


async def test_anchors_are_written_and_checked(roles):
    tid, uid = roles["tid"], roles["ids"]["admin"]
    await put(tid, uid, 2)
    assert await audit_anchor.write_anchors() >= 1
    rep = await verify(tid)
    assert rep.ok and rep.anchors_checked >= 1


async def test_python_and_sql_hashes_agree_on_awkward_values(roles):
    tid, uid = roles["tid"], roles["ids"]["admin"]
    p = Principal(tenant_id=tid, user_id=uid, email="x@sec.test", principals=frozenset())
    async with db.tenant_conn(tid) as conn:
        await audit.record(conn, tid, "connector_updated", actor=p, details={
            "nested": {"z": [1, 2.5, None, True], "a": "\"quoted\"\n\ttab \\ backslash"}, "emoji": "🔑", "": ""},
            query="line1\nline2 \u0001 ctrl", doc_ids=["a,b", "c\"d", ""])
        await audit.record(conn, tid, "audit_exported", actor_kind="system")
    assert (await verify(tid)).ok


async def test_admin_events_are_recorded(roles):
    http, h = roles["http"], bearer(roles["keys"]["admin"])
    tid = roles["tid"]
    uid = (await http.post("/v1/tenant/users", headers=h, json={"email": "new@sec.test"})).json()["user_id"]
    await http.patch(f"/v1/tenant/users/{uid}", headers=h, json={"role": "auditor", "groups": ["x"]})
    k = (await http.post("/v1/keys", headers=h, json={"label": "k"})).json()
    await http.delete(f"/v1/keys/{k['id']}", headers=h)
    sa = (await http.post("/v1/tenant/service-accounts", headers=h, json={"name": "bot-sec", "scopes": ["search"]})).json()
    await http.delete(f"/v1/tenant/service-accounts/{sa['user_id']}", headers=h)
    await http.put("/v1/tenant/sso", headers=h, json={"issuer": "https://idp.example.com", "client_id": "c",
                                                       "client_secret": "s3cr3t-value"})
    await http.delete("/v1/tenant/sso", headers=h)
    await http.get("/v1/tenant/audit.csv", headers=h)
    t = (await http.post("/v1/tenant/scim-tokens", headers=h, json={"source": "okta"})).json()
    await http.delete(f"/v1/tenant/scim-tokens/{t['id']}", headers=h)
    await http.delete(f"/v1/tenant/users/{uid}", headers=h)
    await audit.drain()
    async with db.system_conn() as conn:
        rows = await (await conn.execute("SELECT action, details::text AS d, actor_user_id FROM access_log "
                                          "WHERE tenant_id = %s", (tid,))).fetchall()
    actions = {r["action"] for r in rows}
    want = {"user_added", "role_changed", "groups_changed", "key_created", "key_revoked", "service_account_created",
            "service_account_deleted", "sso_config_changed", "sso_config_deleted", "audit_exported",
            "scim_token_created", "scim_token_revoked", "user_removed"}
    assert want <= actions, want - actions
    assert not any("s3cr3t-value" in (r["d"] or "") or t["token"] in (r["d"] or "") for r in rows)
    role = next(json.loads(r["d"]) for r in rows if r["action"] == "role_changed")
    assert role == {"email": "new@sec.test", "from": "member", "to": "auditor"}
    assert (await verify(tid)).ok


async def test_unknown_actions_are_refused():
    with pytest.raises(AssertionError):
        audit.log_event(uuid.uuid4(), "made_up_action")
