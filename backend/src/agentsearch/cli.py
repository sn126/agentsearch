"""Bootstrap CLI: tenants, users, groups, API keys, budgets."""
import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime, timedelta

from agentsearch import db
from agentsearch.auth import hash_key
from agentsearch.config import settings
from agentsearch.db.migrate import migrate
from agentsearch.tenancy import insert_key, new_invite_code, set_tenant_budget


async def bootstrap(tenant: str, user: str, groups: list[str], role: str | None = None) -> dict:
    """Create tenant/user/key. The first user of a tenant becomes admin unless `role` says otherwise."""
    async with db.system_conn() as conn:
        t = await (await conn.execute(
            "INSERT INTO tenant (name) VALUES (%s) ON CONFLICT (name) DO UPDATE SET name = EXCLUDED.name "
            "RETURNING id", (tenant,))).fetchone()
        first = (await (await conn.execute(
            "SELECT count(*) AS n FROM app_user WHERE tenant_id = %s", (t["id"],))).fetchone())["n"] == 0
        eff = role or ("admin" if first else "member")
        u = await (await conn.execute(
            "INSERT INTO app_user (tenant_id, email, role) VALUES (%s, %s, %s) ON CONFLICT (tenant_id, email) "
            "DO UPDATE SET role = CASE WHEN %s THEN EXCLUDED.role ELSE app_user.role END RETURNING id",
            (t["id"], user, eff, role is not None))).fetchone()
        for g in groups:
            await conn.execute(
                "INSERT INTO group_membership VALUES (%s, %s, %s) ON CONFLICT DO NOTHING", (t["id"], g, user))
        k = await insert_key(conn, t["id"], u["id"], "bootstrap")
    return {"tenant_id": str(t["id"]), "user_id": str(u["id"]), "api_key": k["api_key"]}


async def keys_cmd(a) -> dict:
    """`agentsearch keys ...` (crypto/kms.py, crypto/envelope.py). Never prints key material."""
    from pathlib import Path

    from agentsearch.crypto import envelope, kms
    if a.keys_cmd == "status":
        return await envelope.status()
    if a.keys_cmd == "kek-generate":
        out = Path(a.out)
        if out.exists():
            raise SystemExit(f"{out} exists; refusing to overwrite a key file")
        kms.write_secret_file(out, kms.new_local_keyset_json())
        return {"written": str(out), "mode": "0600", "uri": "local://default"}
    if a.keys_cmd in ("kek-rotate", "kek-drop-old"):
        f = Path(a.file)
        if a.keys_cmd == "kek-rotate":
            new, kid = kms.rotate_local_keyset_json(f.read_text())
            kms.write_secret_file(f, new)
            return {"file": str(f), "new_primary_key_id": kid,
                    "next": "restart api/worker, then `agentsearch keys rewrap --force`"}
        new, removed = kms.drop_local_keys(f.read_text())
        kms.write_secret_file(f, new)
        return {"file": str(f), "removed_keys": removed}
    if a.keys_cmd == "rewrap":
        return await envelope.rewrap_all(force=a.force)
    async with db.system_conn() as conn:
        rows = await (await conn.execute(
            "SELECT k.tenant_id FROM tenant_keyset k JOIN tenant t ON t.id = k.tenant_id "
            "WHERE %s::text IS NULL OR t.name = %s", (a.tenant, a.tenant))).fetchall()
    fn = envelope.rotate_dek if a.keys_cmd == "rotate-dek" else envelope.drop_old_deks
    out = [await fn(r["tenant_id"]) for r in rows]
    if a.keys_cmd == "rotate-dek":
        from agentsearch import audit
        async with db.system_conn() as conn:
            for r in out:
                await audit.record(conn, r["tenant_id"], "dek_rotated", actor_kind="operator",
                                   target_type="tenant", target_id=r["tenant_id"],
                                   details={"primary_key_id": r["primary_key_id"], "keys": r["keys"]})
    return {"tenants": out}


def _key(name: str, default_kind: str = "group") -> str:
    return name if name.startswith(("group:", "user:")) else f"{default_kind}:{name}"


async def group_nest(tenant: str, parent: str, child: str, remove: bool = False) -> dict:
    """Nested group membership from the operator (source 'local'), e.g. group `ap-clerks` inside `finance`."""
    from agentsearch import identity
    async with db.system_conn() as conn:
        t = await (await conn.execute("SELECT id FROM tenant WHERE name = %s", (tenant,))).fetchone()
        if t is None:
            raise SystemExit(f"no workspace named {tenant!r}")
        pk, ck = _key(parent), _key(child)
        if remove:
            g, c = await identity.find(conn, t["id"], pk), await identity.find(conn, t["id"], ck)
            changed = bool(g and c and await identity.remove_member(conn, t["id"], g["id"], c["id"], "local"))
        else:
            changed = await identity.nest(conn, t["id"], ck, pk, "local")
    return {"parent": pk, "child": ck, "changed": changed, "removed": remove}


async def set_budget(tenant: str, scope: str, limit: float) -> None:
    period = datetime.now(UTC).strftime("%Y-%m")
    async with db.system_conn() as conn:
        t = await (await conn.execute("SELECT id FROM tenant WHERE name = %s", (tenant,))).fetchone()
        if scope == "tenant":
            await set_tenant_budget(conn, t["id"], limit, settings().default_tenant_budget_usd)
        await conn.execute(
            """INSERT INTO budget (tenant_id, scope, period, limit_usd) VALUES (%s, %s, %s, %s)
               ON CONFLICT (tenant_id, scope, period) DO UPDATE SET limit_usd = EXCLUDED.limit_usd""",
            (t["id"], scope, period, limit))


async def set_allowed_roots(tenant: str, roots: list[str]) -> list[str]:
    """Operator approval of extra directories for the tenant's files connectors (resolved, existing dirs only)."""
    from pathlib import Path
    resolved = [str(Path(r).resolve(strict=True)) for r in roots]
    async with db.system_conn() as conn:
        await conn.execute("UPDATE tenant SET allowed_file_roots = %s WHERE name = %s", (resolved, tenant))
    return resolved


async def set_verified_domains(tenant: str, domains: list[str]) -> list[str]:
    """Operator verification of the email domains that belong to a workspace. Members at these
    domains receive `domain:<d>`, i.e. see documents shared with "anyone at <d>". Only list a domain whose every
    workspace member address really is controlled by that organization (e.g. sign-in restricted to it by SSO)."""
    ds = sorted({d.strip().lower().lstrip("@") for d in domains if d.strip()})
    bad = [d for d in ds if "." not in d or "@" in d or " " in d]
    if bad:
        raise SystemExit(f"not a domain: {', '.join(bad)}")
    async with db.system_conn() as conn:
        r = await conn.execute("UPDATE tenant SET verified_domains = %s WHERE name = %s", (ds, tenant))
        if r.rowcount != 1:
            raise SystemExit(f"no workspace named {tenant!r}")
    return ds


async def resync_acl(tenant: str, connector: str, start: bool, force: bool, refetch: bool = False) -> dict:
    """Recompute every document's ACL for one connector: clear its read checkpoint so the next sync re-lists all
    files (gdrive: files.list instead of the changes feed; files: full rescan). Documents whose ACL changed get a new
    version (content_hash covers the ACL), and the outbox reindexes them. Refuses while a sync is running, because
    that sync would write its own checkpoint back; --force skips that check (for a stale `running` row).
    Files whose source revision is unchanged are not downloaded again (their ACL is part of the revision);
    --refetch forgets the stored revisions so every file is downloaded and extracted again."""
    async with db.system_conn() as conn:
        c = await (await conn.execute(
            "SELECT c.id, c.tenant_id, c.kind, c.name FROM connector c JOIN tenant t ON t.id = c.tenant_id "
            "WHERE t.name = %s AND (c.id::text = %s OR c.name = %s) AND c.status <> 'deleted'",
            (tenant, connector, connector))).fetchall()
        if len(c) != 1:
            raise SystemExit(f"expected one connector {connector!r} in {tenant!r}, found {len(c)}")
        c = c[0]
        running = await (await conn.execute(
            "SELECT count(*) AS n FROM sync_run WHERE connector_id = %s AND status = 'running'", (c["id"],))
        ).fetchone()
        if running["n"] and not force:
            raise SystemExit("a sync is running for this connector; wait for it to finish (or pass --force if the "
                             "sync_run row is stale)")
        n = await (await conn.execute(
            "SELECT count(*) AS n FROM document WHERE connector_id = %s AND NOT deleted", (c["id"],))).fetchone()
        await conn.execute("UPDATE connector SET checkpoint = NULL WHERE id = %s", (c["id"],))
        if refetch:
            await conn.execute("UPDATE document SET source_revision = NULL WHERE connector_id = %s", (c["id"],))
            await conn.execute("DELETE FROM connector_skip WHERE connector_id = %s", (c["id"],))
    out = {"connector_id": str(c["id"]), "kind": c["kind"], "name": c["name"], "documents": n["n"],
           "checkpoint": "cleared", "sync": "not started (next scheduled or manual sync re-lists everything)"}
    if start:
        from agentsearch.workflows.connector_sync import start_sync
        out["sync"] = await start_sync(str(c["tenant_id"]), str(c["id"]))
    return out


async def make_invite(budget: float | None, uses: int, days: float | None, note: str | None) -> dict:
    code = new_invite_code()
    exp = datetime.now(UTC) + timedelta(days=days) if days else None
    async with db.system_conn() as conn:
        await conn.execute(
            "INSERT INTO invite (code_hash, prefix, note, budget_usd, max_uses, expires_at) "
            "VALUES (%s, %s, %s, %s, %s, %s)", (hash_key(code), code[:8], note, budget, uses, exp))
    return {"code": code, "max_uses": uses, "expires_at": str(exp) if exp else None, "budget_usd": budget}


async def directory_cmd(a: argparse.Namespace) -> dict:
    """`directory sync|configure|status|remove`: identity directory pulls (Google / Entra) for one workspace."""
    from agentsearch.tasks import queue
    from agentsearch.workflows import directory_sync as ds
    async with db.system_conn() as conn:
        t = await (await conn.execute("SELECT id FROM tenant WHERE name = %s", (a.tenant,))).fetchone()
    if t is None:
        raise SystemExit(f"no workspace named {a.tenant!r}")
    tid = t["id"]
    try:
        if a.directory_cmd == "sync":
            if a.dry_run:  # pull and reconcile here, roll back: what a sync would change
                return {"dry_run": True, "stats": await ds.dry_run_inline(tid, a.source)}
            task_id = await ds.start_sync(tid, a.source)
            if not a.wait:
                return {"task_id": task_id}
            row = await queue.wait(task_id, timeout_s=a.timeout)
            return {"task_id": task_id, "state": row["state"], "result": row["result"], "error": row["error"]}
        if a.directory_cmd == "configure":
            cfg = None
            if a.config_file:
                cfg = json.load(sys.stdin if a.config_file == "-" else open(a.config_file))  # noqa: ASYNC230 - one-shot CLI read
            row = await ds.configure(tid, a.source, cfg, cron=a.cron, paused=a.pause)
            return {"source": row["source"], "schedule_cron": row["schedule_cron"], "paused": row["paused"]}
        if a.directory_cmd == "remove":
            return {"removed": await ds.remove(tid, a.source)}
        return {"sources": await ds.status(tid, a.runs)}
    except Exception as e:
        if type(e).__name__ in ("NotConfigured", "SyncAlreadyRunning", "ConfigError", "CronError", "SecretKeyMissing",
                                  "SecretError"):
            raise SystemExit(str(e)) from None
        raise


def model_cmd(a: argparse.Namespace) -> int:
    """`model doctor` / `model routes`. Exit status 1 on a refused config or a model below its declared tier."""
    from agentsearch.llm import doctor, routing

    try:
        r = routing.routing()
        if a.model_cmd == "routes":
            print(json.dumps({"preset": r.preset, "local_models_only": r.local_models_only, "pinned": r.pinned,
                              "stages": r.table(), "problems": r.problems()}, indent=1))
            return 1 if r.problems() else 0
        res = asyncio.run(doctor.doctor(a.model, endpoint_name=a.endpoint, context_probe=a.context_probe))
    except routing.RoutingError as e:
        print(json.dumps({"error": str(e)}), file=sys.stderr)
        return 1
    print(json.dumps(res, indent=1))
    if a.save:
        doctor.save(res, settings().model_doctor_file)
        print(f"saved to {settings().model_doctor_file}", file=sys.stderr)
    from agentsearch.llm.capabilities import tier_at_least
    return 0 if tier_at_least(res["tier"], res["declared_tier"]) else 1


async def index_cmd(a: argparse.Namespace) -> dict:
    from agentsearch import index
    from agentsearch.index import backfill, pg
    if a.index_cmd == "status":
        return await index.describe()
    if a.index_cmd == "lexical":
        return await pg.create_bm25_index()
    tid = None
    if a.tenant:
        async with db.system_conn() as conn:
            t = await (await conn.execute("SELECT id FROM tenant WHERE name = %s", (a.tenant,))).fetchone()
        if t is None:
            raise SystemExit(f"no workspace named {a.tenant!r}")
        tid = str(t["id"])
    return await backfill.backfill(tid, a.batch, text=not a.no_text)


async def lifecycle_cmd(a) -> dict:
    from agentsearch.lifecycle import ops, retention, scan
    if a.lifecycle_cmd == "status":
        return await ops.status()
    if a.lifecycle_cmd == "clean-raw":
        return await ops.clean_raw(a.apply)
    if a.lifecycle_cmd == "scan":
        return await scan.scan(a.needle)
    tid = None
    if a.tenant:
        async with db.system_conn() as conn:
            t = await (await conn.execute("SELECT id FROM tenant WHERE name = %s", (a.tenant,))).fetchone()
        if t is None:
            raise SystemExit(f"no workspace named {a.tenant!r}")
        tid = t["id"]
    return await retention.retention_pass(tenant_id=tid)


async def facts_cmd(a: argparse.Namespace) -> object:
    from agentsearch.facts import tasks as ft
    if a.facts_cmd == "status":
        return await ft.status(a.tenant)
    if a.facts_cmd == "backfill":
        return await ft.backfill(a.tenant, a.limit, a.dry_run, a.force)
    if a.facts_cmd == "resolve":
        from agentsearch.facts import store
        async with db.system_conn() as conn:
            t = await (await conn.execute("SELECT id FROM tenant WHERE name = %s", (a.tenant,))).fetchone()
        if t is None:
            raise SystemExit(f"no workspace named {a.tenant!r}")
        async with db.tenant_conn(t["id"]) as conn:
            return {"names": await store.rebuild_aliases(conn, str(t["id"]))}
    types = None if a.types is None else ([] if a.types == "all" else [x.strip() for x in a.types.split(",")])
    return await ft.set_settings(a.tenant, a.self_name, None if types == [] else types,
                                 reset_policy=a.types == "all")


def main() -> None:
    ap = argparse.ArgumentParser(prog="agentsearch")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("migrate")
    b = sub.add_parser("bootstrap")
    b.add_argument("--tenant", required=True)
    b.add_argument("--user", required=True)
    b.add_argument("--groups", default="")
    b.add_argument("--role", choices=["admin", "member"], default=None,
                   help="default: admin for the first user of a tenant, member otherwise")
    iv = sub.add_parser("invite", help="mint a sign-up invite code (printed once)")
    iv.add_argument("--budget", type=float, default=None, help="monthly tenant budget USD (default: deployment default)")
    iv.add_argument("--uses", type=int, default=1)
    iv.add_argument("--days", type=float, default=14)
    iv.add_argument("--note", default=None)
    bs = sub.add_parser("budget")
    bs.add_argument("--tenant", required=True)
    bs.add_argument("--scope", default="tenant")
    bs.add_argument("--limit", type=float, required=True)
    rt = sub.add_parser("roots", help="set the extra directories a tenant's files connectors may read")
    rt.add_argument("--tenant", required=True)
    rt.add_argument("--root", action="append", default=[], help="absolute directory (repeatable; none clears)")
    vd = sub.add_parser("domains", help="set the email domains verified as the workspace's own (domain sharing)")
    vd.add_argument("--tenant", required=True)
    vd.add_argument("--domain", action="append", default=[], help="e.g. example.com (repeatable; none clears)")
    ra = sub.add_parser("resync-acl", help="re-list every document of a connector on its next sync (recompute ACLs)")
    ra.add_argument("--tenant", required=True)
    ra.add_argument("--connector", required=True, help="connector id or name")
    ra.add_argument("--start", action="store_true", help="also start the sync now (a worker runs it)")
    ra.add_argument("--force", action="store_true", help="ignore a sync_run row still marked running")
    ra.add_argument("--refetch", action="store_true", help="download every file again, even if unchanged")
    md = sub.add_parser("model", help="model layer: probe a model (doctor) or show the per-stage routing")
    msub = md.add_subparsers(dest="model_cmd", required=True)
    dr = msub.add_parser("doctor", help="probe a configured model with contract calls and classify it (T0-T3)")
    dr.add_argument("--model", required=True, help="model id from the routing config (AS_MODELS_FILE / presets)")
    dr.add_argument("--endpoint", help="probe through this endpoint instead of the model's own")
    dr.add_argument("--context-probe", type=int, default=0, metavar="TOKENS",
                    help="also check recall at the start of about TOKENS tokens of input (slow on local models)")
    dr.add_argument("--save", action="store_true", help="record the result in AS_MODEL_DOCTOR_FILE (routing uses it)")
    msub.add_parser("routes", help="print the stage x tier model table and any problems with it")
    bf = sub.add_parser("acl-backfill", help="identity graph + acl_set backfill/repair and report (idempotent)")
    bf.add_argument("--tenant", default=None, help="one workspace (default: all)")
    bf.add_argument("--gc", action="store_true", help="also delete acl_sets no document references")
    bf.add_argument("--dry-run", action="store_true", help="report only; roll back")
    gn = sub.add_parser("group-nest", help="make a group (or user:<email>) a member of a group (source local)")
    gn.add_argument("--tenant", required=True)
    gn.add_argument("--parent", required=True, help="group name, e.g. finance (key group:finance)")
    gn.add_argument("--child", required=True, help="group name, or user:<email>")
    gn.add_argument("--remove", action="store_true")
    st = sub.add_parser("scim-token", help="create a SCIM provisioning token (printed once)")
    st.add_argument("--tenant", required=True)
    st.add_argument("--source", choices=["entra", "okta", "generic"], default="entra")
    st.add_argument("--label", default=None)
    dr = sub.add_parser("directory", help="identity directory pulls (Google Workspace / Entra ID) for a workspace")
    dsub = dr.add_subparsers(dest="directory_cmd", required=True)
    for name, hlp in (("sync", "pull the directory now (a task on the worker queue; --dry-run: here, rolled back)"),
                      ("configure", "set a directory's credentials / schedule (secrets are sealed)"),
                      ("status", "configured directories and their last syncs"),
                      ("remove", "delete a directory's configuration and schedule")):
        d = dsub.add_parser(name, help=hlp)
        d.add_argument("--tenant", required=True)
        if name != "status":
            d.add_argument("--source", choices=["entra", "google"], required=True)
    ds_ = dsub.choices["sync"]
    ds_.add_argument("--dry-run", action="store_true", help="report what would change; write nothing")
    ds_.add_argument("--no-wait", dest="wait", action="store_false", help="print the task id and return")
    ds_.add_argument("--timeout", type=float, default=600, help="seconds to wait for the sync")
    dc = dsub.choices["configure"]
    dc.add_argument("--config-file", default=None, help="JSON with the directory's credentials ('-': stdin)")
    dc.add_argument("--cron", default=None, help="schedule (default 0 */6 * * *, every 6 hours)")
    dc.add_argument("--pause", dest="pause", action="store_true", default=None)
    dc.add_argument("--resume", dest="pause", action="store_false")
    dsub.choices["status"].add_argument("--runs", type=int, default=5)
    ix = sub.add_parser("index", help="chunk index: status, Postgres backfill, BM25 index")
    isub = ix.add_subparsers(dest="index_cmd", required=True)
    isub.add_parser("status", help="search backend, writers, lexical mode (BM25 via pg_textsearch or tsvector)")
    ib = isub.add_parser("backfill", help="build the Postgres chunk index from stored chunks + embeddings (no "
                         "re-embedding) and copy document text into Postgres; idempotent")
    ib.add_argument("--tenant", default=None, help="one workspace by name (default: all)")
    ib.add_argument("--batch", type=int, default=200, help="documents per transaction")
    ib.add_argument("--no-text", action="store_true", help="skip copying object-store text into document_version")
    isub.add_parser("lexical", help="create the BM25 index if pg_textsearch is installed, and report the mode")
    lc = sub.add_parser("lifecycle", help="data lifecycle: status, retention pass, raw copies, scan")
    lsub = lc.add_subparsers(dest="lifecycle_cmd", required=True)
    lsub.add_parser("status", help="open/overdue erasures; what retention and the raw-copy cleanup would delete "
                    "(counts only)")
    lr = lsub.add_parser("retention", help="run one retention pass now (deletes: preview with `status` first)")
    lr.add_argument("--tenant", default=None, help="one workspace by name (default: all)")
    lcr = lsub.add_parser("clean-raw", help="delete raw text blobs whose text is in Postgres and staged sync "
                          "batches (preview unless --apply)")
    lcr.add_argument("--apply", action="store_true")
    lsc = lsub.add_parser("scan", help="raw search for a string in every table, Valkey, OpenSearch and the object "
                          "store (slow; prints locations only)")
    lsc.add_argument("needle")
    ky = sub.add_parser("keys", help="envelope encryption: KEK and per-tenant data keys")
    ksub = ky.add_subparsers(dest="keys_cmd", required=True)
    ksub.add_parser("status", help="current KEK, accepted KEKs, keysets per KEK")
    kg = ksub.add_parser("kek-generate", help="write a new local KEK keyset file (mode 0600; never printed)")
    kg.add_argument("--out", required=True)
    kr = ksub.add_parser("kek-rotate", help="add a new primary key to a local KEK keyset file (old keys kept)")
    kr.add_argument("--file", required=True)
    kd = ksub.add_parser("kek-drop-old", help="remove non-primary keys from a local KEK file (after rewrap)")
    kd.add_argument("--file", required=True)
    rw = ksub.add_parser("rewrap", help="re-wrap every tenant keyset under the current KEK (KEK rotation)")
    rw.add_argument("--force", action="store_true", help="also keysets already on the current KEK URI (local KEK "
                    "rotation keeps the URI)")
    rd = ksub.add_parser("rotate-dek", help="add a new primary data key for a tenant (or all); run `secrets "
                         "reencrypt` afterwards")
    rd.add_argument("--tenant", default=None, help="workspace name (default: every tenant with a keyset)")
    dd = ksub.add_parser("drop-old-deks", help="remove non-primary data keys (only after `secrets reencrypt`)")
    dd.add_argument("--tenant", default=None)
    sc = sub.add_parser("secrets", help="stored secrets: move to the envelope format / current data key")
    scsub = sc.add_subparsers(dest="secrets_cmd", required=True)
    re_ = scsub.add_parser("reencrypt", help="re-encrypt legacy (AS_SECRET_KEY) and old-data-key values; idempotent")
    re_.add_argument("--dry-run", action="store_true")
    scsub.add_parser("legacy-count", help="values still in the legacy format (0: AS_SECRET_KEY can go)")
    au = sub.add_parser("audit", help="audit log hash chain")
    ausub = au.add_subparsers(dest="audit_cmd", required=True)
    av = ausub.add_parser("verify", help="recompute each tenant's chain; exit 1 on any problem")
    av.add_argument("--tenant", default=None, help="workspace name or id (default: all)")
    ausub.add_parser("anchor", help="record the current chain heads as anchors now (also runs daily)")
    sx = sub.add_parser("siem", help="ee/ SIEM export")
    sxsub = sx.add_subparsers(dest="siem_cmd", required=True)
    sxsub.add_parser("export", help="deliver pending audit events to every configured sink once")
    fc = sub.add_parser("facts", help="fact layer: extraction status, backfill, aliases, settings")
    fsub = fc.add_subparsers(dest="facts_cmd", required=True)
    fs = fsub.add_parser("status", help="documents per type and card status (missing = never extracted)")
    fs.add_argument("--tenant", default=None)
    fb = fsub.add_parser("backfill", help="queue extraction for documents without a current card (missing, older "
                         "version, failed, or another schema/pipeline version); idempotent")
    fb.add_argument("--tenant", default=None)
    fb.add_argument("--limit", type=int, default=None)
    fb.add_argument("--force", action="store_true", help="re-extract every live document")
    fb.add_argument("--dry-run", action="store_true", help="count and estimate the model cost; queue nothing")
    fr = fsub.add_parser("resolve", help="rebuild the entity alias table now")
    fr.add_argument("--tenant", required=True)
    fse = fsub.add_parser("settings", help="the organisation's own names and the doc types that get facts")
    fse.add_argument("--tenant", required=True)
    fse.add_argument("--self-name", action="append", default=None, help="repeatable")
    fse.add_argument("--types", default=None, help="comma-separated doc types; 'all' = every type with a schema")
    a = ap.parse_args()

    if a.cmd == "model":
        sys.exit(model_cmd(a))

    async def run():
        try:
            if a.cmd == "migrate":
                print(await migrate())
                from agentsearch.connectors.secrets import encrypt_existing
                print({"0008_connector_secrets": await encrypt_existing()})
            elif a.cmd == "bootstrap":
                print(await bootstrap(a.tenant, a.user, [g for g in a.groups.split(",") if g], a.role))
            elif a.cmd == "invite":
                print(await make_invite(a.budget, a.uses, a.days, a.note))
            elif a.cmd == "roots":
                print(await set_allowed_roots(a.tenant, a.root))
            elif a.cmd == "domains":
                print(await set_verified_domains(a.tenant, a.domain))
            elif a.cmd == "resync-acl":
                print(await resync_acl(a.tenant, a.connector, a.start, a.force, a.refetch))
            elif a.cmd == "acl-backfill":
                from agentsearch.identity.backfill import backfill
                for rep in await backfill(a.tenant, a.gc, a.dry_run):
                    print(rep)
            elif a.cmd == "group-nest":
                print(await group_nest(a.tenant, a.parent, a.child, a.remove))
            elif a.cmd == "scim-token":
                from agentsearch.ee.scim.router import create_token
                async with db.system_conn() as conn:
                    t = await (await conn.execute("SELECT id FROM tenant WHERE name = %s", (a.tenant,))).fetchone()
                if t is None:
                    raise SystemExit(f"no workspace named {a.tenant!r}")
                tok = await create_token(t["id"], a.source, a.label)
                print({**tok, "id": str(tok["id"]), "created_at": str(tok["created_at"])})
            elif a.cmd == "directory":
                print(json.dumps(await directory_cmd(a), indent=2, default=str))
            elif a.cmd == "index":
                print(await index_cmd(a))
            elif a.cmd == "lifecycle":
                print(json.dumps(await lifecycle_cmd(a), indent=2, default=str))
            elif a.cmd == "keys":
                print(await keys_cmd(a))
            elif a.cmd == "secrets":
                from agentsearch.crypto import reencrypt
                print(await (reencrypt.reencrypt_all(a.dry_run) if a.secrets_cmd == "reencrypt"
                             else reencrypt.count_legacy()))
            elif a.cmd == "audit":
                if a.audit_cmd == "anchor":
                    from agentsearch.workflows.audit_anchor import write_anchors
                    print({"anchors_written": await write_anchors()})
                else:
                    from agentsearch.audit_chain import verify_all
                    reps = await verify_all(a.tenant)
                    for rep in reps:
                        print(rep.as_dict())
                    if not all(r.ok for r in reps):
                        raise SystemExit(1)
            elif a.cmd == "siem":
                try:
                    from agentsearch.ee.siem.exporter import export_all
                except ModuleNotFoundError:
                    raise SystemExit("SIEM export is part of the ee/ pack, which is not installed") from None
                for r in await export_all():
                    print(r)
            elif a.cmd == "facts":
                print(await facts_cmd(a))
            elif a.cmd == "budget":
                await set_budget(a.tenant, a.scope, a.limit)
                print("ok")
        finally:
            await db.close_pools()

    asyncio.run(run())


if __name__ == "__main__":
    main()
