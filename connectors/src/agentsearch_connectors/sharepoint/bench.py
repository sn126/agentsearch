"""SharePoint connector throughput against a synthetic fake-Graph tenant. Connector only: no backend,
no embedding; the fake server runs in its own process so it does not share the connector's interpreter.

    python -m agentsearch_connectors.sharepoint.bench --items 100000 [--max-records 20] [--auth cert|secret]
        [--change-pct 1] [--out result.json]

Phases: initial sync (discovery, delta listing, batched permission reads, downloads), no-change resync (delta only),
and a change round (--change-pct of files edited, the same share re-permissioned). Each phase calls read() until
the checkpoint says done, carrying the checkpoint and the `known` revisions as the backend would. Reported per
phase: wall time, read() calls, items listed/fetched/downloaded, permission reads, Graph and $batch calls, and
rates. Prints a JSON summary.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import random
import subprocess
import sys
import tempfile
import time

import httpx


def _cert() -> dict:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "agentsearch bench")])
    now = dt.datetime.now(dt.UTC)
    c = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
         .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=1))
         .not_valid_after(now + dt.timedelta(days=30)).sign(key, hashes.SHA256()))
    pub = c.public_bytes(serialization.Encoding.PEM).decode()
    return {"bundle": key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                        serialization.NoEncryption()).decode() + pub, "public": pub}


def start_fake(items: int, cert_public: str | None) -> tuple[subprocess.Popen, str]:
    from agentsearch_connectors.sharepoint.fake_graph import synthetic
    data = synthetic(items)
    if cert_public:
        data["certificate_pem_public"] = cert_public
    f = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
    json.dump(data, f)
    f.close()
    p = subprocess.Popen([sys.executable, "-m", "agentsearch_connectors.sharepoint.fake_graph", "--fixture", f.name],
                         stdout=subprocess.PIPE, text=True)
    port = int(p.stdout.readline().split()[1])
    os.unlink(f.name)
    return p, f"http://127.0.0.1:{port}"


def phase(config: dict, known: dict, cp: dict | None, max_records: int) -> tuple[dict, dict]:
    from agentsearch_connectors.sharepoint import read
    t0 = time.monotonic()
    tot: dict[str, int] = {"read_calls": 0}
    while True:
        recs = list(read({"config": config, "checkpoint": cp, "known": known, "max_records": max_records}))
        tot["read_calls"] += 1
        for r in recs[:-1]:
            if r["type"] == "record":
                known[r["doc"]["source_id"]] = r["doc"]["revision"]
            elif r["type"] in ("acl", "skip") and r.get("revision"):
                known[r["source_id"]] = r["revision"]
            elif r["type"] == "delete":
                known.pop(r["source_id"], None)
        for k, v in recs[-1]["stats"].items():
            tot[k] = tot.get(k, 0) + v
        cp = recs[-1]["checkpoint"]
        if recs[-1]["done"]:
            break
    s = time.monotonic() - t0
    tot["seconds"] = round(s, 2)
    tot["listed_per_s"] = round(tot.get("listed", 0) / s, 1)
    tot["fetched_per_s"] = round(tot.get("fetched", 0) / s, 1)
    tot["permission_reads_per_s"] = round(tot.get("permission_reads", 0) / s, 1)
    return tot, cp


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--items", type=int, default=100_000)
    ap.add_argument("--max-records", type=int, default=20)
    ap.add_argument("--auth", choices=("cert", "secret"), default="cert")
    ap.add_argument("--change-pct", type=float, default=1.0)
    ap.add_argument("--out")
    a = ap.parse_args(argv)
    os.environ["AS_CONNECTOR_FIXTURES"] = "1"
    cert = _cert() if a.auth == "cert" else None
    t0 = time.monotonic()
    proc, base = start_fake(a.items, cert["public"] if cert else None)
    setup_s = time.monotonic() - t0
    config = {"tenant_id": "11111111-2222-3333-4444-555555555555", "client_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
              "sites": "all", "include_onedrive": "false",
              "_graph_base": base + "/v1.0", "_login_base": base, "_sharepoint_base": base + "/sp"}
    config.update({"certificate_pem": cert["bundle"]} if cert else {"client_secret": "fake-secret"})
    out = {"items": a.items, "max_records": a.max_records, "auth": a.auth, "fake_setup_s": round(setup_s, 1)}
    try:
        known: dict[str, str] = {}
        out["initial"], cp = phase(config, known, None, a.max_records)
        out["indexed"] = len(known)
        out["no_change"], cp = phase(config, known, cp, a.max_records)
        with httpx.Client(timeout=120) as h:
            items = [v for v in h.get(f"{base}/_admin/items").json().values() if not v["folder"]]
            rnd = random.Random(1)
            n = max(1, int(len(items) * a.change_pct / 100))
            ops = [{"op": "edit", "drive": it["drive"], "item": it["id"], "text": f"edited {i}"}
                   for i, it in enumerate(rnd.sample(items, n))]
            ops += [{"op": "set_perms", "drive": it["drive"], "item": it["id"], "inherit": False,
                     "perms": [{"roles": ["read"], "link": {"scope": "organization", "type": "view"}}]}
                    for it in rnd.sample(items, n)]
            h.post(f"{base}/_admin/mutate", json={"ops": ops}).raise_for_status()
            out["changed"] = {"edited": n, "permissions_changed": n}
        out["change_round"], cp = phase(config, known, cp, a.max_records)
        with httpx.Client() as h:
            out["fake_requests"] = h.get(f"{base}/_admin/stats").json()["requests"]
    finally:
        proc.kill()
    text = json.dumps(out, indent=2)
    print(text)
    if a.out:
        with open(a.out, "w") as f:
            f.write(text + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
