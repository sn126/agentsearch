"""SMB connector against a real SMB server: the test-only Samba container (deploy/compose.ci.yaml, profile
"samba"; scripts/ci starts it and sets AS_TEST_SMB_PORT). Samba stores the NT security descriptors verbatim
(acl_xattr), so the tests set Windows DACLs with AD SIDs the server does not know and resolve them through a
static directory, like a domain member file server would through AD.

Covers: SMB2/3 session, share walk, security descriptor read (READ_CONTROL query info), inheritance on create,
protected DACLs, deny ACEs, change detection (no descriptor read when nothing changed; a content edit gives a
`record`; an ACL edit is found by the full ACL pass, since Samba does not move ChangeTime), deletes, verify and
diagnose."""
import json
import os
import time
import uuid

import pytest

from agentsearch_connectors.smb import diagnose, read, verify
from agentsearch_connectors.smb import sd as sdmod

PORT = os.environ.get("AS_TEST_SMB_PORT")
pytestmark = pytest.mark.skipif(not PORT, reason="AS_TEST_SMB_PORT not set (start the samba compose profile)")
DOM = "S-1-5-21-100-200-300"
DIRECTORY = {"domain_sids": [DOM], "objects": {
    f"{DOM}-2001": {"kind": "user", "upn": "alice@corp.example", "mail": "alice@corp.example"},
    f"{DOM}-2002": {"kind": "user", "upn": "bob@corp.example", "mail": "bob@corp.example"},
    f"{DOM}-1101": {"kind": "group", "name": "Finance", "members": [f"{DOM}-2001", f"{DOM}-2002"]},
}}


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    os.environ["AS_CONNECTOR_FIXTURES"] = "1"
    from agentsearch_connectors.smb.fs import SmbFs
    base = {"server": "127.0.0.1", "port": PORT, "username": "astest", "password": "astest-pass"}
    fs = SmbFs(base)
    run = f"t{uuid.uuid4().hex[:8]}"
    root = f"docs/{run}"
    fs.smb.makedirs(fs.unc(f"{root}/finance"), exist_ok=True, port=int(PORT))
    fs.smb.makedirs(fs.unc(f"{root}/public"), exist_ok=True, port=int(PORT))
    owner = sdmod.parse(fs.read_sd(root)).owner
    # finance: inheritance broken, Finance group reads, Bob denied on one file; public: Everyone reads
    fs.set_sd(f"{root}/finance", sdmod.build(sdmod.SecurityDescriptor(
        owner=owner, control=sdmod.SE_DACL_PROTECTED, dacl=[
            sdmod.allow(f"{DOM}-1101", sdmod.READ_EXECUTE, sdmod.OBJECT_INHERIT | sdmod.CONTAINER_INHERIT),
            sdmod.allow("S-1-5-18", sdmod.FULL_CONTROL, sdmod.OBJECT_INHERIT | sdmod.CONTAINER_INHERIT)])))
    fs.set_sd(f"{root}/public", sdmod.build(sdmod.SecurityDescriptor(owner=owner, control=sdmod.SE_DACL_PROTECTED, dacl=[
        sdmod.allow("S-1-1-0", sdmod.READ_EXECUTE, sdmod.OBJECT_INHERIT | sdmod.CONTAINER_INHERIT),
        sdmod.allow("S-1-5-18", sdmod.FULL_CONTROL, sdmod.OBJECT_INHERIT | sdmod.CONTAINER_INHERIT)])))
    for rel, text in ((f"{root}/finance/budget.txt", "Budget 2027 for the finance team, all lines."),
                      (f"{root}/finance/salaries.txt", "Salaries: Bob must not read this file."),
                      (f"{root}/public/handbook.md", "# Handbook\n\nEveryone in the company reads this.")):
        with fs.smb.open_file(fs.unc(rel), mode="w", port=int(PORT)) as f:
            f.write(text)
    sal = sdmod.parse(fs.read_sd(f"{root}/finance/salaries.txt"))
    fs.set_sd(f"{root}/finance/salaries.txt", sdmod.build(sdmod.SecurityDescriptor(
        owner=sal.owner, control=0, dacl=[sdmod.deny(f"{DOM}-2002"), *sal.dacl])))
    fx = tmp_path_factory.mktemp("smb") / "directory.json"
    fx.write_text(json.dumps({"directory": DIRECTORY}))
    config = {**base, "shares": root, "everyone_domains": "corp.example", "_fixture": str(fx)}
    # the connector closes the shared smbclient connection cache after each op: tests reopen a session
    yield {"root": root, "config": config, "fs": lambda: SmbFs(base)}
    from smbclient import shutil as smbshutil
    f = SmbFs(base)
    smbshutil.rmtree(f.unc(root), port=int(PORT))


def sync(config, known=None, cp=None):
    known, out, stats = dict(known or {}), {}, {}
    while True:
        recs = list(read({"config": config, "checkpoint": cp, "known": known, "max_records": 50}))
        for r in recs[:-1]:
            out.setdefault(r["type"], []).append(r)
        for k, v in recs[-1]["stats"].items():
            stats[k] = stats.get(k, 0) + v
        cp = recs[-1]["checkpoint"]
        if recs[-1]["done"]:
            break
    for r in out.get("record", []):
        known[r["doc"]["source_id"]] = r["doc"]["revision"]
    for r in out.get("acl", []):
        known[r["source_id"]] = r["revision"]
    for r in out.get("delete", []):
        known.pop(r["source_id"], None)
    return out, cp, stats, known


def test_samba_sync_maps_ntfs_acls_and_detects_changes(env):
    root = env["root"]
    out, cp, stats, known = sync(env["config"])
    docs = {r["doc"]["source_id"].removeprefix(root + "/"): r["doc"] for r in out["record"]}
    assert set(docs) == {"finance/budget.txt", "finance/salaries.txt", "public/handbook.md"}
    assert docs["finance/budget.txt"]["acl"] == [f"group:ad:{DOM}-1101"]  # inherited on create; SYSTEM unmapped
    assert docs["finance/salaries.txt"]["acl_deny"] == ["user:bob@corp.example"]
    assert docs["public/handbook.md"]["acl"] == ["domain:corp.example"] and docs["public/handbook.md"]["title"] == \
        "Handbook"
    assert {r["key"] for r in out["principal"]} == {f"group:ad:{DOM}-1101"}
    assert stats["sd_reads"] == 3 and stats["downloaded"] == 3

    out2, cp, stats2, known = sync(env["config"], known, cp)  # nothing changed: listings only
    assert stats2["sd_reads"] == 0 and stats2["downloaded"] == 0 and stats2["unchanged"] == 3

    time.sleep(1.1)
    b = f"{root}/finance/budget.txt"
    fs = env["fs"]()
    cur = sdmod.parse(fs.read_sd(b))
    fs.set_sd(b, sdmod.build(sdmod.SecurityDescriptor(owner=cur.owner, control=0,
                                                      dacl=[sdmod.deny(f"{DOM}-2001"), *cur.dacl])))
    with fs.smb.open_file(fs.unc(f"{root}/public/handbook.md"), mode="w", port=int(PORT)) as f:
        f.write("# Handbook v2\n\nEveryone reads the new version.")
    fs.smb.remove(fs.unc(f"{root}/finance/salaries.txt"), port=int(PORT))
    out3, cp, stats3, known = sync(env["config"], known, cp)
    assert [r["doc"]["source_id"] for r in out3["record"]] == [f"{root}/public/handbook.md"]
    assert [r["source_id"] for r in out3["delete"]] == [f"{root}/finance/salaries.txt"]
    assert stats3["downloaded"] == 1
    # Samba reports ChangeTime = LastWriteTime, so an ACL-only edit is invisible in the listing (NTFS moves
    # ChangeTime); the periodic full ACL pass reads every descriptor and finds it, without a download.
    assert "acl" not in out3
    cp["last_full_acl"] = "2020-01-01T00:00:00+00:00"
    out4, cp, stats4, known = sync(env["config"], known, cp)
    assert [r["source_id"] for r in out4.get("acl", [])] == [b]
    assert out4["acl"][0]["acl_deny"] == ["user:alice@corp.example"]
    assert stats4["downloaded"] == 0 and stats4["sd_reads"] == 2


def test_samba_verify_and_diagnose(env):
    root, cfg = env["root"], env["config"]
    v = lambda rel, email: next(verify({"config": cfg, "source_id": f"{root}/{rel}", "user_email": email}))
    assert v("public/handbook.md", "bob@corp.example")["outcome"] == "ok"
    assert v("finance/missing.txt", "bob@corp.example")["outcome"] == "missing"
    diags = list(diagnose({"config": cfg}))
    assert [d["status"] for d in diags] == ["ok"] * 5, diags
    bad = list(diagnose({"config": {**cfg, "password": "wrong"}}))
    assert bad[0]["status"] == "fail" and "refused" in bad[0]["message"], bad[0]
