"""SharePoint sync throughput through the product path: the sync task runs the connector subprocess
batch by batch against a synthetic fake-Graph tenant, and the writer stores documents, ACLs, chunks and
embeddings. No LLM, no Microsoft calls ($0). Needs the backend infrastructure (Postgres, TEI unless --no-embed).

    python -m agentsearch.evals.syncbench --items 10000 [--no-embed] [--max-records 20] [--out result.json]

--no-embed replaces the TEI call with a constant vector (measures listing, permissions, download, extraction,
chunking and the database writes without the embedding model). --max-records overrides the files fetched per
connector call (the product default is connector_sync.MAX_RECORDS). Phases: initial sync, no-change resync, and a
change round (1 % of files edited, 1 % re-permissioned). Reported per phase: wall time, batches, upserted /
unchanged / ACL-only updates, and the connector's own stats.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import signal
import subprocess
import time
import uuid

import httpx

from agentsearch import cli, db, index, tei
from agentsearch.config import settings
from agentsearch.tasks import queue
from agentsearch.workflows import connector_sync as cs


def _fake(items: int) -> tuple[subprocess.Popen, str]:
    p = subprocess.Popen(["uv", "run", "--quiet", "--project", str(settings().connectors_project), "python", "-m",
                          "agentsearch_connectors.sharepoint.fake_graph", "--synthetic", str(items)],
                         stdout=subprocess.PIPE, text=True, start_new_session=True)  # killpg reaches uv's child
    return p, f"http://127.0.0.1:{int(p.stdout.readline().split()[1])}"


async def _phase(tid: str, cid: str) -> dict:
    t0 = time.monotonic()
    row = await queue.wait(await cs.start_sync(tid, cid), 6 * 3600)
    r = row["result"]
    s = time.monotonic() - t0
    st = r.get("stats") or {}
    return {"seconds": round(s, 1), "status": r["status"], "upserted": r["upserted"], "unchanged": r["unchanged"],
            "deleted": r["deleted"], "errors": r["errors"], "batches": st.get("batches", 0),
            "acl_updated": st.get("acl_updated", 0), "permission_reads": st.get("permission_reads", 0),
            "delta_pages": st.get("delta_pages", 0), "graph_calls": st.get("graph_calls", 0),
            "process_ms": st.get("process_ms", 0),
            "docs_per_s": round(r["upserted"] / s, 1) if s else 0.0}


async def run(items: int, no_embed: bool, max_records: int | None) -> dict:
    os.environ["AS_CONNECTOR_FIXTURES"] = "1"
    if no_embed:
        dim = 384

        async def fake_embed(texts, batch=None, **_kw):
            return [[0.0] * (dim - 1) + [1.0] for _ in texts]
        tei.embed = fake_embed  # type: ignore[assignment]
    if max_records:
        cs.MAX_RECORDS = max_records
    proc, base = _fake(items)
    tenant = f"t-syncbench-{uuid.uuid4().hex[:8]}"
    info = await cli.bootstrap(tenant, "admin@contoso.example", [])
    tid = info["tenant_id"]
    cid = str(uuid.uuid4())
    out: dict = {"items": items, "no_embed": no_embed, "max_records": cs.MAX_RECORDS}
    try:
        async with db.tenant_conn(tid) as conn:
            await conn.execute(
                "INSERT INTO connector (id, tenant_id, kind, name, config) VALUES (%s, %s, 'sharepoint', 'bench', "
                "%s::jsonb)", (cid, tid, json.dumps({
                    "tenant_id": "11111111-2222-3333-4444-555555555555",
                    "client_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", "client_secret": "fake-secret",
                    "sites": "all", "include_onedrive": "false", "org_domains": "contoso.example",
                    "_graph_base": base + "/v1.0", "_login_base": base, "_sharepoint_base": base + "/sp"})))
        from agentsearch.workflows.worker import build_worker
        async with build_worker(None, fire_schedules=False, poll_s=0.2):
            out["initial"] = await _phase(tid, cid)
            out["no_change"] = await _phase(tid, cid)
            async with httpx.AsyncClient(timeout=120) as h:
                its = [v for v in (await h.get(f"{base}/_admin/items")).json().values() if not v["folder"]]
                rnd = random.Random(1)
                n = max(1, len(its) // 100)
                ops = [{"op": "edit", "drive": it["drive"], "item": it["id"], "text": f"edited {i}"}
                       for i, it in enumerate(rnd.sample(its, n))]
                ops += [{"op": "set_perms", "drive": it["drive"], "item": it["id"], "inherit": False,
                         "perms": [{"roles": ["read"], "link": {"scope": "organization", "type": "view"}}]}
                        for it in rnd.sample(its, n)]
                (await h.post(f"{base}/_admin/mutate", json={"ops": ops})).raise_for_status()
            out["change_round"] = await _phase(tid, cid)
    finally:
        os.killpg(proc.pid, signal.SIGKILL)
        for ix in index.writers():
            await ix.drop_tenant(tid)
        async with db.system_conn() as conn:
            await conn.execute("DELETE FROM tenant WHERE name = %s", (tenant,))
        await db.close_pools()
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--items", type=int, default=10_000)
    ap.add_argument("--no-embed", action="store_true")
    ap.add_argument("--max-records", type=int)
    ap.add_argument("--out")
    a = ap.parse_args()
    out = asyncio.run(run(a.items, a.no_embed, a.max_records))
    text = json.dumps(out, indent=2)
    print(text)
    if a.out:
        with open(a.out, "w") as f:
            f.write(text + "\n")


if __name__ == "__main__":
    main()
