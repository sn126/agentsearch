"""SMB/NTFS connector: security descriptor parsing, DACL -> ACL key mapping (never wider than Windows), change
detection, deletes, resumable walks and group refresh, on the fixture file system (no server needed)."""
import copy
import json
import random
from pathlib import Path

import pytest

from agentsearch_connectors import fixture_truth
from agentsearch_connectors.smb import acl as aclmod
from agentsearch_connectors.smb import diagnose, read, verify
from agentsearch_connectors.smb import sd as sdmod
from agentsearch_connectors.smb.directory import StaticResolver

FIX = Path(__file__).parent / "fixtures" / "smb_company.json"
DOM = "S-1-5-21-100-200-300"


@pytest.fixture
def fixture_env(monkeypatch):
    monkeypatch.setenv("AS_CONNECTOR_FIXTURES", "1")


def load() -> dict:
    return json.loads(FIX.read_text())


def write_fixture(tmp_path, data) -> str:
    p = tmp_path / "fx.json"
    p.write_text(json.dumps(data))
    return str(p)


def cfg(path) -> dict:
    return {"_fixture": str(path), "shares": "docs", "everyone_domains": "corp.example"}


def run_all(config, known=None, cp=None, max_records=500):
    """Read calls until done; -> (records by type, final checkpoint, stats summed)."""
    known = dict(known or {})
    out: dict[str, list] = {}
    stats: dict[str, int] = {}
    for _ in range(500):
        recs = list(read({"config": config, "checkpoint": cp, "known": known, "max_records": max_records}))
        c = recs[-1]
        assert c["type"] == "checkpoint" and sum(r["type"] == "checkpoint" for r in recs) == 1
        for r in recs[:-1]:
            out.setdefault(r["type"], []).append(r)
        for k, v in c["stats"].items():
            stats[k] = stats.get(k, 0) + v
        cp = c["checkpoint"]
        if c["done"]:
            return out, cp, stats
    raise AssertionError("walk did not finish")


def apply_known(known: dict, out: dict) -> dict:
    """What the backend's change-detection manifest looks like after these records."""
    k = dict(known)
    for r in out.get("record", []):
        k[r["doc"]["source_id"]] = r["doc"]["revision"]
    for r in out.get("acl", []) + out.get("skip", []) + out.get("unchanged", []):
        if r.get("revision"):
            k[r["source_id"]] = r["revision"]
    for r in out.get("delete", []):
        k.pop(r["source_id"], None)
    return k


# ------------------------------------------------------------------------------------------------ descriptors
def test_sd_roundtrip_and_flags():
    d = sdmod.SecurityDescriptor(owner=f"{DOM}-500", group=f"{DOM}-513", control=sdmod.SE_DACL_PROTECTED, dacl=[
        sdmod.deny(f"{DOM}-1105", sdmod.READ_EXECUTE, sdmod.INHERITED),
        sdmod.allow("S-1-1-0", sdmod.FULL_CONTROL, sdmod.OBJECT_INHERIT | sdmod.CONTAINER_INHERIT),
        sdmod.allow("S-1-3-0", sdmod.FULL_CONTROL, sdmod.INHERIT_ONLY)])
    p = sdmod.parse(sdmod.build(d))
    assert p.owner == d.owner and p.group == d.group and p.protected
    assert p.dacl == d.dacl
    assert p.dacl[0].deny and p.dacl[0].inherited and p.dacl[0].reads
    assert not p.dacl[2].applies_to_object
    null = sdmod.parse(sdmod.build(sdmod.SecurityDescriptor(owner="S-1-5-18", dacl=None)))
    assert null.dacl is None
    assert sdmod.parse(sdmod.build(sdmod.SecurityDescriptor(dacl=[]))).dacl == []


def test_sd_malformed_is_rejected():
    good = sdmod.build(sdmod.SecurityDescriptor(owner="S-1-5-18", dacl=[sdmod.allow("S-1-1-0")]))
    for bad in (b"", good[:10], good[:-3], b"\x02" + good[1:]):
        with pytest.raises(sdmod.SDError):
            sdmod.parse(bad)


def test_sd_object_ace_and_audit_ace_skipped():
    import struct
    sid = sdmod.pack_sid(f"{DOM}-2001")
    obj = struct.pack("<BBHII", sdmod.ACCESS_ALLOWED_OBJECT, 0, 8 + 4 + 16 + len(sid), sdmod.READ_EXECUTE, 1) + \
        b"\x11" * 16 + sid
    audit = struct.pack("<BBHI", 0x02, 0, 8 + len(sid), sdmod.READ_EXECUTE) + sid
    aces = obj + audit
    acl = struct.pack("<BBHHH", 4, 0, 8 + len(aces), 2, 0) + aces
    raw = struct.pack("<BBHIIII", 1, 0, sdmod.SE_DACL_PRESENT | sdmod.SE_SELF_RELATIVE, 0, 0, 0, 20) + acl
    p = sdmod.parse(raw)
    assert [(a.type, a.sid) for a in p.dacl] == [(sdmod.ACCESS_ALLOWED_OBJECT, f"{DOM}-2001")]


# ------------------------------------------------------------------------------------------------ mapping
def mapper(policy=None, directory=None):
    return aclmod.Mapper(StaticResolver(directory or load()["directory"]),
                         policy or aclmod.Policy(everyone_domains=["corp.example"]))


def test_mapping_rules():
    m = mapper()
    desc = sdmod.SecurityDescriptor(owner=f"{DOM}-2002", dacl=[
        sdmod.allow(f"{DOM}-2008"),  # henry: UPN and mail differ -> both keys
        sdmod.allow(f"{DOM}-1101"),  # group -> group key + reported
        sdmod.allow(f"{DOM}-1199"),  # deleted account -> nothing
        sdmod.allow("S-1-5-21-9-9-9-1"),  # foreign -> unresolved key
        sdmod.allow("S-1-5-32-544", sdmod.FULL_CONTROL),  # BUILTIN\Administrators -> nothing
        sdmod.allow("S-1-5-18", sdmod.FULL_CONTROL),  # SYSTEM -> nothing
        sdmod.allow(f"{DOM}-2004", sdmod.WRITE_ONLY),  # no read bit -> nothing
        sdmod.allow(f"{DOM}-2005", sdmod.READ_EXECUTE, sdmod.INHERIT_ONLY | sdmod.OBJECT_INHERIT),  # not on object
        sdmod.allow("S-1-1-0"),  # Everyone -> domain grant
        sdmod.allow(aclmod.OWNER_RIGHTS),  # -> the owner (bob)
    ])
    r = m.map(desc)
    assert r.allow == {"user:hford@corp.example", "user:henry.ford@corp.example", f"group:ad:{DOM}-1101",
                       "group:ad:S-1-5-21-9-9-9-1", "domain:corp.example", "user:bob@corp.example"}
    assert r.deny == set() and r.groups == {f"{DOM}-1101"} and r.unresolved == {"S-1-5-21-9-9-9-1"}


def test_deny_rules_fail_closed():
    m = mapper()
    cases = {
        f"{DOM}-2005": {"user:erin@corp.example"},  # resolved user
        f"{DOM}-1102": {f"group:ad:{DOM}-1102"},  # resolved group, members all nameable
        f"{DOM}-1105": {f"group:ad:{DOM}-1105", "public"},  # group with a foreign member: partial
        "S-1-5-21-9-9-9-7": {"group:ad:S-1-5-21-9-9-9-7", "public"},  # unknown SID
        "S-1-1-0": {"public"},  # deny Everyone
        "S-1-5-32-544": {"group:ad:S-1-5-32-544", "public"},  # builtin local group: membership unknown
        f"{DOM}-1199": set(),  # deleted account: no token carries it
        "S-1-5-18": set(),  # SYSTEM never reads over SMB as a person
    }
    for sid, want in cases.items():
        r = m.map(sdmod.SecurityDescriptor(dacl=[sdmod.deny(sid), sdmod.allow("S-1-1-0")]))
        assert r.deny == want, sid
        assert not (r.allow & r.deny)


def test_everyone_without_domains_grants_nothing():
    m = mapper(aclmod.Policy())
    r = m.map(sdmod.SecurityDescriptor(dacl=[sdmod.allow("S-1-1-0"), sdmod.allow(f"{DOM}-513")]))
    assert r.allow == set() and "everyone_unmapped" in r.flags
    r = mapper(aclmod.Policy(everyone_domains=["corp.example"], builtin_users_is_everyone=True)).map(
        sdmod.SecurityDescriptor(dacl=[sdmod.allow(aclmod.BUILTIN_USERS)]))
    assert r.allow == {"domain:corp.example"}


def _random_world(rnd: random.Random) -> tuple[dict, list[sdmod.Ace]]:
    users = [f"{DOM}-{3000 + i}" for i in range(rnd.randint(2, 6))]
    groups = [f"{DOM}-{4000 + i}" for i in range(rnd.randint(1, 5))]
    objs = {u: {"kind": "user", "upn": f"u{u[-4:]}@corp.example",
                "mail": f"m{u[-4:]}@corp.example" if rnd.random() < 0.3 else f"u{u[-4:]}@corp.example"}
            for u in users}
    foreign = "S-1-5-21-9-9-9-77"
    for g in groups:
        pool = users + groups + [foreign]
        objs[g] = {"kind": "group", "members": [m for m in pool if m != g and rnd.random() < 0.3]}
    sids = users + groups + [foreign, "S-1-1-0", "S-1-5-11", f"{DOM}-513", f"{DOM}-1999", "S-1-5-18",
                             "S-1-5-32-544", aclmod.OWNER_RIGHTS, aclmod.BUILTIN_USERS]
    masks = [sdmod.READ_EXECUTE, sdmod.FULL_CONTROL, sdmod.WRITE_ONLY, sdmod.GENERIC_READ, sdmod.FILE_READ_DATA]
    aces = []
    for _ in range(rnd.randint(0, 7)):
        t = sdmod.ACCESS_DENIED if rnd.random() < 0.35 else sdmod.ACCESS_ALLOWED
        flags = rnd.choice([0, 0, sdmod.INHERITED, sdmod.INHERIT_ONLY | sdmod.OBJECT_INHERIT])
        aces.append(sdmod.Ace(t, flags, rnd.choice(masks), rnd.choice(sids)))
    if rnd.random() < 0.5:  # canonical order, as Windows writes it
        aces = [a for a in aces if a.deny and not a.inherited] + [a for a in aces if a.allow and not a.inherited] + \
               [a for a in aces if a.deny and a.inherited] + [a for a in aces if a.allow and a.inherited]
    return {"domain_sids": [DOM], "objects": objs}, aces


def _product_keys(directory: dict, mapped_groups: dict, user_sid: str, verified: bool) -> set[str]:
    """What acl.principals_for gives the user: own keys, closure over the reported group members, public, domain."""
    o = directory["objects"][user_sid]
    keys = {f"user:{o['upn']}", f"user:{o['mail']}"} if o["upn"] != o["mail"] else {f"user:{o['upn']}"}
    keys.add("public")
    if verified:
        keys.add("domain:corp.example")
    changed = True
    while changed:
        changed = False
        for g, members in mapped_groups.items():
            if g not in keys and keys & set(members):
                keys.add(g)
                changed = True
    return keys


@pytest.mark.parametrize("seed", range(8))
def test_property_mapping_never_wider_than_windows(seed):
    """Random DACLs (canonical or not, inherited, inherit-only, read and non-read masks, deny on users, groups,
    partial groups, unknown/deleted/builtin/well-known SIDs, OWNER RIGHTS) and random nested AD groups: for every
    user, agentsearch's evaluation of the mapped ACL (allow ∩ P ≠ ∅ ∧ deny ∩ P = ∅ over the closure of the
    reported group memberships) never grants what Windows' access check refuses."""
    rnd = random.Random(1000 + seed)
    for _ in range(150):
        directory, aces = _random_world(rnd)
        owner = rnd.choice([s for s, o in directory["objects"].items() if o["kind"] == "user"])
        desc = sdmod.SecurityDescriptor(owner=owner, dacl=aces if rnd.random() > 0.05 else None)
        m = aclmod.Mapper(StaticResolver(directory), aclmod.Policy(everyone_domains=["corp.example"]))
        r = m.map(desc)
        prin = __import__("agentsearch_connectors.smb", fromlist=["Principals"]).Principals(m)
        groups = {rec["key"]: rec["members"] for rec in prin.groups(set(r.groups)) if rec["kind"] == "group"}
        res = StaticResolver(directory)
        for u, o in directory["objects"].items():
            if o["kind"] != "user":
                continue
            token = {u, *res.token_groups(u), "S-1-1-0", "S-1-5-11", "S-1-5-2", f"{DOM}-513"}
            win = aclmod.windows_can_read(desc, token, owner_sid=owner)
            keys = _product_keys(directory, groups, u, verified=True)
            ours = bool(keys & r.allow) and not (keys & r.deny)
            assert not (ours and not win), (seed, u, desc, r)


# ------------------------------------------------------------------------------------------------ connector
def test_fixture_sync_zero_leaks(fixture_env):
    data = load()
    out, cp, stats = run_all(cfg(FIX))
    docs = {r["doc"]["source_id"]: r["doc"] for r in out["record"]}
    groups = {r["key"]: r["members"] for r in out.get("principal", []) if r["kind"] == "group"}
    aliases = {}
    for r in out.get("principal", []):
        if r["kind"] == "user":
            for a in r.get("alias_keys", []):
                aliases[a] = r["key"]
    truth = fixture_truth.smb_truth(data)
    narrowing = set(data["narrowing"])
    for user, info in data["users"].items():
        email = info["email"]
        keys = {f"user:{email}", "public"}
        if email.endswith("@corp.example"):
            keys.add("domain:corp.example")
        keys |= {k for a, k in aliases.items() if a == f"user:{email}"}
        changed = True
        while changed:
            changed = False
            for g, mem in groups.items():
                if g not in keys and keys & set(mem):
                    keys.add(g)
                    changed = True
        ours = {s for s, d in docs.items() if keys & set(d["acl"]) and not keys & set(d.get("acl_deny", []))}
        want = set(truth[user]) & set(docs)
        assert not ours - want, f"{user}: LEAK {sorted(ours - want)}"
        assert want - ours <= narrowing, f"{user}: misses {sorted(want - ours - narrowing)}"
    # the topologies are really exercised
    assert "docs/finance/reports/q4.txt" in truth["alice"] and "docs/finance/reports/q4.txt" not in truth["gina"]
    assert "docs/finance/budget.txt" in truth["gina"]  # three-deep nesting
    assert "docs/shared/secret-plans.txt" not in truth["erin"]
    assert stats["unresolved"] > 0 and "docs/public/logo.png" in {r["source_id"] for r in out["skip"]}
    assert cp["groups"] and cp["walk"] is None


def test_change_detection_acl_only_content_and_deletes(fixture_env, tmp_path):
    data = load()
    path = write_fixture(tmp_path, data)
    out, cp, s1 = run_all(cfg(path))
    known = apply_known({}, out)
    assert s1["downloaded"] == len(out["record"]) and s1["sd_reads"] >= len(out["record"])
    # no change: nothing read but the listings
    out2, cp, s2 = run_all(cfg(path), known, cp)
    assert s2["sd_reads"] == 0 and s2["downloaded"] == 0 and "record" not in out2 and "acl" not in out2
    assert s2["unchanged"] == s1["listed"]
    assert {r["key"] for r in out2["principal"]} >= {f"group:ad:{DOM}-1101"}  # groups refreshed each walk
    # an ACL edit (ChangeTime moves, LastWriteTime does not) -> acl record, no download
    fin = data["fs"]["shares"]["docs"]["children"]["finance"]["children"]
    fin["budget.txt"]["acl"] = [["deny", f"{DOM}-2002", "read"]]
    fin["budget.txt"]["ctime"] = "2026-02-01T00:00:00+00:00"
    # a content edit, a deleted file, a deleted folder
    data["fs"]["shares"]["docs"]["children"]["hr"]["children"]["reviews.txt"].update(
        text="Reviews v2 with more words in it.", mtime="2026-03-01T00:00:00+00:00")
    del data["fs"]["shares"]["docs"]["children"]["shared"]["children"]["orphan.txt"]
    del data["fs"]["shares"]["docs"]["children"]["projects"]
    path = write_fixture(tmp_path, data)
    out3, cp, s3 = run_all(cfg(path), known, cp)
    assert [r["source_id"] for r in out3["acl"]] == ["docs/finance/budget.txt"]
    assert out3["acl"][0]["acl_deny"] == ["user:bob@corp.example"]
    assert [r["doc"]["source_id"] for r in out3["record"]] == ["docs/hr/reviews.txt"]
    assert s3["downloaded"] == 1
    assert {r["source_id"] for r in out3["delete"]} == {"docs/shared/orphan.txt", "docs/projects/plan.txt",
                                                         "docs/projects/owner.txt"}


def test_resumable_walk_and_full_acl_pass(fixture_env, tmp_path):
    out, cp, stats = run_all({**cfg(FIX)}, max_records=2)
    assert len(out["record"]) == 17 and stats["fetched"] == 18
    known = apply_known({}, out)
    # full ACL pass due: every descriptor is read again, nothing downloaded, nothing changes
    cp["last_full_acl"] = "2020-01-01T00:00:00+00:00"
    out2, cp2, s2 = run_all(cfg(FIX), known, cp)
    assert s2["sd_reads"] == 17 and s2["downloaded"] == 0 and "acl" not in out2
    assert cp2["last_full_acl"] > "2026"


def test_group_membership_change_is_reported_without_file_changes(fixture_env, tmp_path):
    data = load()
    path = write_fixture(tmp_path, data)
    out, cp, _ = run_all(cfg(path))
    known = apply_known({}, out)
    data["directory"]["objects"][f"{DOM}-1103"]["members"] = []  # gina leaves Auditors
    out2, _, _ = run_all(cfg(write_fixture(tmp_path, data)), known, cp)
    g = {r["key"]: r["members"] for r in out2["principal"] if r["kind"] == "group"}
    assert g[f"group:ad:{DOM}-1103"] == []


def test_verify_and_diagnose(fixture_env):
    c = cfg(FIX)
    v = lambda sid, email: next(verify({"config": c, "source_id": sid, "user_email": email}))["outcome"]
    assert v("docs/finance/reports/q4.txt", "alice@corp.example") == "ok"
    assert v("docs/finance/reports/q4.txt", "bob@corp.example") == "denied"
    assert v("docs/shared/history.txt", "gina@corp.example") == "ok"  # granted to her SID history
    assert v("docs/nope.txt", "alice@corp.example") == "missing"
    assert v("docs/public/handbook.txt", "frank@partner.example") == "unsupported"
    diags = list(diagnose({"config": c}))
    assert [d["status"] for d in diags] == ["ok"] * 5, diags
    diags = list(diagnose({"config": {**c, "everyone_domains": ""}}))
    assert diags[-1]["status"] == "skipped"
    bad = list(diagnose({"config": {**c, "shares": "nosuch"}}))
    assert bad[1]["status"] == "fail" and bad[2]["status"] == "skipped"


def test_fixture_hooks_need_the_env(monkeypatch):
    monkeypatch.delenv("AS_CONNECTOR_FIXTURES", raising=False)
    diags = list(diagnose({"config": {**cfg(FIX), "server": ""}}))
    assert diags[0]["status"] == "fail"  # the fixture is ignored: a server is required


def test_unreadable_descriptor_is_skipped(fixture_env, tmp_path, monkeypatch):
    from agentsearch_connectors.smb import fs as fsmod
    monkeypatch.setattr(fsmod.FixtureFs, "read_sd", lambda self, rel: b"\x01\x00garbage")
    out, _, _ = run_all(cfg(FIX))
    assert "record" not in out and all(r["reason"] in ("unreadable", "unsupported") for r in out["skip"])


def test_rev_parse():
    from agentsearch_connectors.smb import make_rev, parse_rev
    r = make_rev("abc", "2026-12-16T20:25:21.659169+00:00", "d1")
    assert parse_rev(r) == ("abc", "2026-12-16T20:25:21.659169+00:00", "d1")
    assert parse_rev("other") is None and parse_rev(None) is None


def test_fixture_copy_is_independent():
    a = load()
    b = copy.deepcopy(a)
    b["users"].pop("alice")
    assert "alice" in a["users"]
