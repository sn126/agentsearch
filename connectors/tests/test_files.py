import json
import os
import subprocess
import sys

from agentsearch_connectors import files


def _read(root, cp=None, max_records=200):
    recs = list(files.read({"config": {"root": str(root)}, "checkpoint": cp, "max_records": max_records}))
    return [r for r in recs if r["type"] != "checkpoint"], recs[-1]


def _tree(tmp_path):
    (tmp_path / "a.md").write_text("# Alpha\nhello")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "b.txt").write_text("bee")
    (tmp_path / "sub" / ".acl.json").write_text(json.dumps({"principals": ["group:eng"]}))
    (tmp_path / "sub" / "deep").mkdir()
    (tmp_path / "sub" / "deep" / "c.html").write_text("<html><title>Cee</title><body><p>see</p><script>x</script></body></html>")
    (tmp_path / "ignore.bin").write_bytes(b"\0")


def test_read_and_acl_inheritance(tmp_path):
    _tree(tmp_path)
    recs, cp = _read(tmp_path)
    docs = {r["doc"]["source_id"]: r["doc"] for r in recs}
    assert set(docs) == {"a.md", "sub/b.txt", "sub/deep/c.html"}
    assert docs["a.md"]["acl"] == ["public"] and docs["a.md"]["title"] == "Alpha"
    assert docs["sub/b.txt"]["acl"] == ["group:eng"]
    assert docs["sub/deep/c.html"]["acl"] == ["group:eng"]
    assert docs["sub/deep/c.html"]["title"] == "Cee" and docs["sub/deep/c.html"]["text"] == "see"
    assert cp["done"] and set(cp["checkpoint"]["seen"]) == set(docs)


def test_incremental_delete_and_acl_only_change(tmp_path):
    _tree(tmp_path)
    _, cp = _read(tmp_path)
    recs, cp2 = _read(tmp_path, cp["checkpoint"])
    assert recs == []
    (tmp_path / "sub" / ".acl.json").write_text(json.dumps({"principals": ["group:ops"]}))
    recs, cp3 = _read(tmp_path, cp2["checkpoint"])
    assert {r["doc"]["source_id"] for r in recs} == {"sub/b.txt", "sub/deep/c.html"}
    assert all(r["doc"]["acl"] == ["group:ops"] for r in recs)
    (tmp_path / "a.md").unlink()
    recs, _ = _read(tmp_path, cp3["checkpoint"])
    assert recs == [{"type": "delete", "source_id": "a.md"}]


def test_deny_entries(tmp_path):
    """.acl.json {"principals": [...], "deny": [...]}: records carry acl_deny; the deny list is part of the
    change key (a deny-only change re-emits); folders without deny keep their previous ACL hash."""
    _tree(tmp_path)
    _, cp = _read(tmp_path)
    (tmp_path / "sub" / ".acl.json").write_text(json.dumps({"principals": ["group:eng", "user:u@x"],
                                                            "deny": ["group:contractors", "user:u@x"]}))
    recs, cp2 = _read(tmp_path, cp["checkpoint"])
    docs = {r["doc"]["source_id"]: r["doc"] for r in recs}
    assert set(docs) == {"sub/b.txt", "sub/deep/c.html"}
    assert docs["sub/b.txt"]["acl"] == ["group:eng"]  # deny wins: user:u@x is not allowed
    assert docs["sub/b.txt"]["acl_deny"] == ["group:contractors", "user:u@x"]
    (tmp_path / "sub" / ".acl.json").write_text(json.dumps({"principals": ["group:eng", "user:u@x"],
                                                            "deny": ["group:contractors"]}))
    recs, _ = _read(tmp_path, cp2["checkpoint"])
    assert {r["doc"]["source_id"] for r in recs} == {"sub/b.txt", "sub/deep/c.html"}
    v = lambda sid, email: list(files.verify({"config": {"root": str(tmp_path)}, "source_id": sid,
                                              "user_email": email}))[0]["outcome"]
    assert v("sub/b.txt", "u@x") == "unsupported"  # a group deny may apply: Postgres decides
    (tmp_path / "sub" / ".acl.json").write_text(json.dumps({"principals": ["user:u@x", "public"],
                                                            "deny": ["user:u@x"]}))
    assert v("sub/b.txt", "u@x") == "denied"
    assert files.split_acl(["public", "!user:a", "user:a"]) == (["public"], ["user:a"])


def test_pagination(tmp_path):
    for i in range(5):
        (tmp_path / f"f{i}.txt").write_text(f"doc {i}")
    seen, cp = [], None
    for _ in range(10):
        recs, c = _read(tmp_path, cp, max_records=2)
        seen += [r["doc"]["source_id"] for r in recs]
        cp = c["checkpoint"]
        if c["done"]:
            break
    assert seen == [f"f{i}.txt" for i in range(5)]
    recs, _ = _read(tmp_path, cp, 2)
    assert recs == []


def test_verify(tmp_path):
    _tree(tmp_path)
    v = lambda sid, email="u@x": list(files.verify({"config": {"root": str(tmp_path)}, "source_id": sid, "user_email": email}))[0]
    assert v("a.md")["outcome"] == "ok"
    assert v("nope.md")["outcome"] == "missing"
    assert v("sub/b.txt")["outcome"] == "unsupported"
    (tmp_path / "sub" / ".acl.json").write_text(json.dumps({"principals": ["user:other@x"]}))
    assert v("sub/b.txt")["outcome"] == "denied"
    h = v("a.md")["content_hash"]
    assert list(files.verify({"config": {"root": str(tmp_path)}, "source_id": "a.md", "user_email": "u", "content_hash": "zz"}))[0]["outcome"] == "changed"
    assert h


def test_cli_subprocess(tmp_path):
    _tree(tmp_path)
    env = {**os.environ}
    out = subprocess.run([sys.executable, "-m", "agentsearch_connectors.files", "read"], input=json.dumps(
        {"config": {"root": str(tmp_path)}, "checkpoint": None, "max_records": 10}), capture_output=True, text=True, env=env)
    assert out.returncode == 0, out.stderr
    lines = [json.loads(x) for x in out.stdout.splitlines()]
    assert lines[-1]["type"] == "checkpoint" and len(lines) == 4
    bad = subprocess.run([sys.executable, "-m", "agentsearch_connectors.files", "read"], input='{"config":{"root":"/nonexistent"}}', capture_output=True, text=True)
    assert bad.returncode == 1 and "not a directory" in bad.stderr


def test_symlinks_escaping_the_root_are_skipped(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("top secret")
    root = tmp_path / "root"
    root.mkdir()
    (root / "ok.md").write_text("# fine")
    (root / "real").mkdir()
    (root / "real" / "inner.txt").write_text("inner")
    (root / "file_link.txt").symlink_to(outside / "secret.txt")  # file symlink out of the root
    (root / "dir_link").symlink_to(outside, target_is_directory=True)  # directory symlink out of the root
    (root / "inside_link.txt").symlink_to(root / "real" / "inner.txt")  # stays inside: allowed
    (root / "broken.txt").symlink_to(outside / "missing.txt")
    recs, _ = _read(root)
    ids = {r["doc"]["source_id"] for r in recs}
    assert ids == {"ok.md", "real/inner.txt", "inside_link.txt"}
    assert all("top secret" not in r["doc"]["text"] for r in recs)


def test_root_must_exist_and_symlinked_root_is_resolved(tmp_path):
    import pytest
    with pytest.raises(ValueError):
        list(files.read({"config": {"root": str(tmp_path / "nope")}}))
    real = tmp_path / "real"
    real.mkdir()
    (real / "a.md").write_text("# a")
    (tmp_path / "link").symlink_to(real, target_is_directory=True)
    recs, _ = _read(tmp_path / "link")
    assert [r["doc"]["source_id"] for r in recs] == ["a.md"]


def test_office_and_pdf_files(tmp_path):
    from test_extract import docx_bytes, pdf_bytes

    (tmp_path / "contract.pdf").write_bytes(pdf_bytes(["Signed contract with Acme Corp"]))
    (tmp_path / "scan.pdf").write_bytes(pdf_bytes([]))
    (tmp_path / "memo.docx").write_bytes(docx_bytes(["Board memo about hiring plans"]))
    recs, cp = _read(tmp_path)
    docs = {r["doc"]["source_id"]: r["doc"] for r in recs if r["type"] == "record"}
    assert "Acme Corp" in docs["contract.pdf"]["text"] and docs["contract.pdf"]["content_type"] == "application/pdf"
    assert docs["memo.docx"]["text"] == "Board memo about hiring plans"
    assert [(r["source_id"], r["reason"]) for r in recs if r["type"] == "skip"] == [("scan.pdf", "no_text")]
    assert cp["done"]
