"""directory_sync task: scheduled directory pulls on the task queue, against a fake directory. First
sync, incremental changes, coexistence with SCIM edges, dry run, kill -9 mid-fetch resume, schedule fires once with
two workers, startup schedule reconcile, and the admin status API. No live Google / Microsoft calls."""
import asyncio
import json
import uuid

import httpx
import pytest

from agentsearch import acl, db, identity
from agentsearch.api.app import create_app
from agentsearch.config import settings
from agentsearch.crypto import envelope, kms
from agentsearch.tasks import queue, schedules
from agentsearch.tasks.worker import Worker, collect
from agentsearch.workflows import directory_sync as ds

from .fake_directory import group, member, opener, user
from .test_task_substrate import TEST_CRON, spawn, sysq, until  # noqa: F401 - spawn is a fixture

pytestmark = pytest.mark.integration
ENTRA_CFG = {"azure_tenant": "contoso", "client_id": "app-1", "client_secret": "s3cret-value"}


@pytest.fixture(autouse=True)
def _kek(tmp_path, monkeypatch):
    """Directory credentials are sealed with the tenant's envelope key, which needs a KEK. CI provides one
    (AS_KMS_LOCAL_KEYSET_FILE); without it, a throwaway local KEK for this test (also handed to worker processes)."""
    if not envelope.configured():
        f = tmp_path / "kek.json"
        kms.write_secret_file(f, kms.new_local_keyset_json())
        monkeypatch.setattr(settings(), "kms_local_keyset_file", f)
        envelope.invalidate()
        yield
        envelope.invalidate()
    else:
        yield


def base_state() -> dict:
    return {
        "users": [user("u-alice", "alice@y.test"), user("u-bob", "bob@y.test"), user("u-carol", "carol@y.test"),
                  user("u-dave", "dave@y.test")],
        "groups": [group("g-eng", "eng@y.test"), group("g-team", "team@y.test")],
        "members": {"g-eng": [member("u-alice"), member("g-team", "group")],
                    "g-team": [member("u-bob"), member("u-carol")]},
    }


@pytest.fixture
async def world(tenant_factory):
    admin = await tenant_factory("admin@y.test", [])
    users = {n: await tenant_factory(f"{n}@y.test", [], tenant=admin["tenant"])
             for n in ("alice", "bob", "carol", "dave")}
    return admin, users


async def keys_of(tid, info) -> set[str]:
    async with db.tenant_conn(tid) as conn:
        return set((await acl.principals_for(conn, uuid.UUID(tid), uuid.UUID(info["user_id"]))).principals)


async def epoch(tid) -> int:
    async with db.tenant_conn(tid) as conn:
        return await identity.epoch(conn, tid)


async def run_sync(tid, source="entra", **kw) -> dict:
    """Enqueue a sync and run it on an in-process worker. -> the finished task row."""
    kinds, _ = collect(["agentsearch.workflows.directory_sync"])
    task_id = await ds.start_sync(tid, source, **kw)
    async with Worker(kinds, {"system": 1}, lease_s=5, poll_s=0.1, fire_schedules=False):
        return await queue.wait(task_id, 60)


async def audit_events(tid) -> list[dict]:
    async with db.tenant_conn(tid) as conn:
        return await (await conn.execute(
            "SELECT action, actor_kind, target_id, details FROM access_log WHERE action LIKE 'directory%%' "
            "ORDER BY seq")).fetchall()


async def runs(tid) -> list[dict]:
    async with db.tenant_conn(tid) as conn:
        return await (await conn.execute("SELECT * FROM directory_sync_run ORDER BY started_at")).fetchall()


async def test_first_sync_then_incremental_changes_and_scim_coexistence(world, monkeypatch):
    admin, u = world
    tid = admin["tenant_id"]
    state = base_state()
    monkeypatch.setattr(ds, "OPEN_SOURCE", opener(state))
    row = await ds.configure(tid, "entra", ENTRA_CFG)
    assert row["schedule_cron"] == "0 */6 * * *"  # default: every 6 hours
    async with db.system_conn() as conn:  # the secret is sealed at rest, never plaintext
        stored = (await (await conn.execute("SELECT config FROM directory_source WHERE tenant_id = %s",
                                            (tid,))).fetchone())["config"]
    assert "s3cret-value" not in json.dumps(stored) and stored["azure_tenant"] == "contoso"
    assert stored["client_secret"]["__enc"].startswith("as2:")  # envelope format under the tenant's keyset

    e0 = await epoch(tid)
    t1 = await run_sync(tid)
    assert t1["state"] == "completed", t1["error"]
    st = t1["result"]["stats"]
    assert st["users"] == 4 and st["groups"] == 2 and st["edges_added"] == 4 and st["edges_removed"] == 0
    assert st["pages"] >= 5 and st["unresolved"] == 0 and st["epoch_bumps"] == 1
    assert await epoch(tid) == e0 + 1  # one bump for the whole sync, not one per row
    assert {"group:eng@y.test", "group:team@y.test"} <= await keys_of(tid, u["bob"])
    assert "group:eng@y.test" in await keys_of(tid, u["alice"])
    assert "group:team@y.test" not in await keys_of(tid, u["alice"])
    [r1] = await runs(tid)
    ev = await audit_events(tid)
    assert [e["action"] for e in ev] == ["directory_configured", "directory_sync_started", "directory_synced"]
    assert ev[2]["actor_kind"] == "system" and ev[2]["details"]["status"] == "completed"
    assert ev[2]["details"]["stats"]["users"] == 4
    assert r1["status"] == "completed" and r1["stats"]["users"] == 4 and str(r1["task_id"]) == str(t1["id"])
    async with db.system_conn() as conn:  # staging is cleared once applied
        assert (await (await conn.execute("SELECT count(*) AS n FROM directory_sync_stage")).fetchone())["n"] == 0

    # a sync that finds nothing new changes nothing and does not bump the epoch
    e1 = await epoch(tid)
    t2 = await run_sync(tid)
    assert t2["result"]["stats"]["edges_added"] == 0 and t2["result"]["stats"]["epoch_bumps"] == 0
    assert await epoch(tid) == e1

    # SCIM asserts its own edges into the same groups; the directory pull must leave them alone
    async with db.tenant_conn(tid) as conn:
        eng = await identity.find(conn, tid, "group:eng@y.test")
        team = await identity.find(conn, tid, "group:team@y.test")
        adm = await identity.find(conn, tid, "user:admin@y.test")
        bob = await identity.find(conn, tid, "user:bob@y.test")
        await identity.add_member(conn, tid, eng["id"], adm["id"], "scim")
        await identity.add_member(conn, tid, team["id"], bob["id"], "scim")

    # incremental change: bob leaves team, dave is suspended, a nested group `ops` (with dave) joins eng
    state["members"]["g-team"] = [member("u-carol")]
    state["users"][3]["active"] = False
    state["groups"].append(group("g-ops", "ops@y.test"))
    state["members"]["g-eng"].append(member("g-ops", "group"))
    state["members"]["g-ops"] = [member("u-dave"), member("u-alice")]
    e2 = await epoch(tid)
    t3 = await run_sync(tid)
    st = t3["result"]["stats"]
    assert t3["state"] == "completed" and st["groups"] == 3
    assert st["edges_added"] == 3 and st["edges_removed"] == 1 and st["deactivated"] == 1 and st["epoch_bumps"] == 1
    assert await epoch(tid) == e2 + 1
    assert "group:eng@y.test" in await keys_of(tid, u["bob"])  # still in team through the SCIM edge
    assert "group:eng@y.test" in await keys_of(tid, admin)  # SCIM edge into eng untouched
    assert await keys_of(tid, u["dave"]) == set()  # deactivated: grants nothing
    assert {"group:ops@y.test", "group:eng@y.test"} <= await keys_of(tid, u["alice"])

    # SCIM's edge goes away: now only the directory's view remains, and bob is out of team (and eng)
    async with db.tenant_conn(tid) as conn:
        await identity.remove_member(conn, tid, team["id"], bob["id"], "scim")
    assert "group:team@y.test" not in await keys_of(tid, u["bob"])
    assert "group:eng@y.test" not in await keys_of(tid, u["bob"])
    assert [r["status"] for r in await runs(tid)] == ["completed"] * 3


async def test_dry_run_reports_and_writes_nothing(world, monkeypatch):
    admin, u = world
    tid = admin["tenant_id"]
    monkeypatch.setattr(ds, "OPEN_SOURCE", opener(base_state()))
    await ds.configure(tid, "entra", ENTRA_CFG)
    e0 = await epoch(tid)
    st = await ds.dry_run_inline(tid, "entra")
    assert st["users"] == 4 and st["edges_added"] == 4 and st["epoch_bumps"] == 1
    assert await epoch(tid) == e0
    assert "group:eng@y.test" not in await keys_of(tid, u["alice"])
    assert await runs(tid) == []
    # as a task: the run is recorded as a dry run and the graph still does not change
    t = await run_sync(tid, dry_run=True)
    assert t["state"] == "completed" and t["result"]["dry_run"] is True
    assert "group:eng@y.test" not in await keys_of(tid, u["alice"])
    assert [r["dry_run"] for r in await runs(tid)] == [True]


async def test_overlap_failure_and_unconfigured(world, monkeypatch):
    admin, _ = world
    tid = admin["tenant_id"]
    with pytest.raises(ds.NotConfigured):
        await ds.start_sync(tid, "google")
    await ds.configure(tid, "google", {"service_account_json": json.dumps({"private_key": "x", "client_email": "e"}),
                                       "admin_email": "admin@y.test"})
    first = await ds.start_sync(tid, "google")
    with pytest.raises(ds.SyncAlreadyRunning):  # single instance per tenant + source
        await ds.start_sync(tid, "google")
    # a directory that refuses us (403) fails the run without retries and says why
    req = httpx.Request("GET", "https://admin.googleapis.com/admin/directory/v1/users")
    denied = httpx.HTTPStatusError("forbidden", request=req, response=httpx.Response(403, request=req))
    monkeypatch.setattr(ds, "OPEN_SOURCE", opener({}, fail_with=denied))
    kinds, _ = collect(["agentsearch.workflows.directory_sync"])
    async with Worker(kinds, {"system": 1}, lease_s=5, poll_s=0.1, fire_schedules=False):
        row = await queue.wait(first, 30)
    assert row["state"] == "failed" and row["attempts"] == 1 and "403" in row["error"]
    [r] = await runs(tid)
    assert r["status"] == "failed" and "403" in r["errors"][0]["error"]
    # the other source is independent: its key is distinct
    assert ds.singleton_key(tid, "google") != ds.singleton_key(tid, "entra")


async def test_startup_reconcile_creates_updates_and_removes_schedules(world):
    admin, _ = world
    tid = admin["tenant_id"]
    await ds.configure(tid, "entra", ENTRA_CFG, cron=TEST_CRON)
    sid = ds.schedule_id_for(tid, "entra")
    async with db.system_conn() as conn:
        s = await schedules.get(conn, sid)
    assert s["cron"] == TEST_CRON and s["kind"] == "directory_sync" and str(s["tenant_id"]) == tid
    assert s["payload"] == {"tenant_id": tid, "source": "entra"}
    async with db.system_conn() as conn:  # schedule lost -> recreated; orphan schedule -> removed
        await conn.execute("DELETE FROM task_schedule WHERE id = %s", (sid,))
        await schedules.upsert(conn, f"directory:{uuid.uuid4()}:google", "directory_sync", TEST_CRON, {})
    assert await ds.reconcile_schedules() >= 2
    async with db.system_conn() as conn:
        assert (await schedules.get(conn, sid))["cron"] == TEST_CRON
        orphans = await (await conn.execute(
            "SELECT id FROM task_schedule WHERE kind = 'directory_sync' AND tenant_id IS NULL")).fetchall()
        assert orphans == []
    await ds.configure(tid, "entra", cron="0 2 * * *", paused=True)  # edit: config kept, schedule follows
    async with db.system_conn() as conn:
        s = await schedules.get(conn, sid)
        assert s["cron"] == "0 2 * * *" and s["paused"]
        await conn.execute("UPDATE task_schedule SET cron = %s, paused = false WHERE id = %s", (TEST_CRON, sid))
    assert await ds.reconcile_schedules() == 1  # drifted row repaired from directory_source
    assert await ds.remove(tid, "entra")
    async with db.system_conn() as conn:
        assert await schedules.get(conn, sid) is None
    ev = await audit_events(tid)  # every CLI configuration change is audited, attributed to the operator
    assert [e["action"] for e in ev] == ["directory_configured", "directory_configured", "directory_removed"]
    assert {e["actor_kind"] for e in ev} == {"operator"} and {e["target_id"] for e in ev} == {"entra"}
    assert ev[0]["details"]["credentials_changed"] and not ev[1]["details"]["credentials_changed"]
    assert "s3cret" not in json.dumps([e["details"] for e in ev])


async def test_status_api_is_admin_only_and_hides_secrets(world, monkeypatch):
    admin, u = world
    tid = admin["tenant_id"]
    monkeypatch.setattr(ds, "OPEN_SOURCE", opener(base_state()))
    await ds.configure(tid, "entra", ENTRA_CFG, cron=TEST_CRON)
    await run_sync(tid)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://t") as c:
        r = await c.get("/v1/tenant/directory", headers={"Authorization": f"Bearer {admin['api_key']}"})
        assert r.status_code == 200, r.text
        [src] = r.json()["sources"]
        assert src["source"] == "entra" and src["schedule_cron"] == TEST_CRON and src["next_fire_at"]
        [run] = src["runs"]
        assert run["status"] == "completed" and run["stats"]["users"] == 4
        assert "s3cret" not in r.text and "config" not in src
        one = await c.get("/v1/tenant/directory/entra?runs=1", headers={"Authorization": f"Bearer {admin['api_key']}"})
        assert one.status_code == 200 and len(one.json()["runs"]) == 1
        assert (await c.get("/v1/tenant/directory/google",
                            headers={"Authorization": f"Bearer {admin['api_key']}"})).status_code == 404
        member_key = u["alice"]["api_key"]
        assert (await c.get("/v1/tenant/directory", headers={"Authorization": f"Bearer {member_key}"})).status_code == 403
        assert (await c.get("/v1/tenant/directory")).status_code == 401


# ---------------------------------------------------------------- real worker processes


def big_state(n: int = 9) -> dict:
    """9 users + 5 groups in pages of 2: 5 + 3 + a page or two per group: well over a dozen reads."""
    users = [user(f"u{i}", f"u{i}@y.test") for i in range(n)]
    groups = [group(f"g{i}", f"g{i}@y.test") for i in range(5)]
    return {"users": users, "groups": groups,
            "members": {f"g{i}": [member(f"u{j}") for j in range(i, n)] for i in range(5)}}


def worker_env(path, **extra) -> dict:
    kek = settings().kms_local_keyset_file
    return {**({"AS_KMS_LOCAL_KEYSET_FILE": str(kek)} if kek else {}), "HARNESS_FAKE_DIRECTORY": str(path), "HARNESS_DIR_DELAY_S": "0.4", **extra}


async def test_kill9_mid_fetch_resumes_without_rereading_finished_pages(world, spawn, tmp_path):
    admin, _u = world
    tid = admin["tenant_id"]
    path = tmp_path / "dir.json"
    state = big_state()
    path.write_text(json.dumps(state))
    await ds.configure(tid, "entra", ENTRA_CFG)
    a = await spawn("A", "system:1", **worker_env(path))
    task_id = await ds.start_sync(tid, "entra")

    async def into_members():
        cp = (await sysq("SELECT checkpoint FROM task WHERE id = %s", task_id))[0]["checkpoint"] or {}
        return cp.get("phase") == "members" and cp.get("group_i", 0) >= 1

    await until(into_members, 60, what="the fetch to reach the second group's members")
    a.kill9()
    await spawn("B", "system:1", **worker_env(path))
    row = await queue.wait(task_id, 90)
    assert row["state"] == "completed" and row["attempts"] == 2, row["error"]
    calls = (tmp_path / "dir.json.calls").read_text().splitlines()
    # every page was read once; at most the page in flight when A died is read again
    assert len(calls) - len(set(calls)) <= 1
    assert calls.count("users::") == 1 and calls.count("groups::") == 1
    st = row["result"]["stats"]
    assert st["users"] == 9 and st["groups"] == 5 and st["edges_added"] == 9 + 8 + 7 + 6 + 5
    [r] = await runs(tid)  # one run for the task, completed
    assert r["status"] == "completed" and r["stats"]["users"] == 9
    async with db.tenant_conn(tid) as conn:
        g0 = await identity.find(conn, tid, "group:g0@y.test")
        assert len(await identity.members(conn, tid, g0["id"], "entra")) == 9


async def test_schedule_fires_once_with_two_workers(world, spawn, tmp_path):
    admin, _ = world
    tid = admin["tenant_id"]
    path = tmp_path / "dir.json"
    path.write_text(json.dumps(base_state()))
    await ds.configure(tid, "entra", ENTRA_CFG, cron=TEST_CRON)  # cannot come due again during the test
    sid = ds.schedule_id_for(tid, "entra")
    async with db.system_conn() as conn:
        fire_at = (await (await conn.execute(
            "UPDATE task_schedule SET next_fire_at = now() - interval '1 second' WHERE id = %s RETURNING next_fire_at",
            (sid,))).fetchone())["next_fire_at"]
    env = worker_env(path, HARNESS_DIR_DELAY_S="0", HARNESS_FIRE_KINDS="directory_sync")
    await spawn("A", "system:1", **env)
    await spawn("B", "system:1", **env)

    async def fired():
        rows = await sysq("SELECT id, state FROM task WHERE idempotency_key LIKE %s", f"sched:{sid}:%")
        return rows and rows[0]["state"] == "completed" and rows[0]["id"]

    task_id = await until(fired, 60, what="the scheduled sync to run")
    await asyncio.sleep(2)  # the other worker had its chance to fire it too
    tasks = await sysq("SELECT id, idempotency_key, kind, singleton_key FROM task WHERE idempotency_key LIKE %s",
                       f"sched:{sid}:%")
    assert [(t["id"], t["idempotency_key"]) for t in tasks] == [(task_id, schedules.fire_key(sid, fire_at))]
    assert tasks[0]["kind"] == "directory_sync" and tasks[0]["singleton_key"] == ds.singleton_key(tid, "entra")
    assert len(await runs(tid)) == 1
    sch = (await sysq("SELECT * FROM task_schedule WHERE id = %s", sid))[0]
    assert sch["last_task_id"] == task_id
