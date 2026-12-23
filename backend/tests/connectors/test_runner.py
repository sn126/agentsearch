"""Runner tests against the real `files` connector subprocess (uv run --project connectors)."""
import json

import pytest

from agentsearch.connectors import runner


async def test_spec_and_read(tmp_path):
    (tmp_path / "a.md").write_text("# A\nhello")
    recs = await runner.run_op("files", "spec", {})
    assert recs[0]["type"] == "spec"
    recs = await runner.run_op("files", "read", {"config": {"root": str(tmp_path)}, "checkpoint": None,
                                                "max_records": 10})
    assert [r["type"] for r in recs] == ["record", "checkpoint"]
    assert recs[0]["doc"]["acl"] == ["public"]


async def test_failure_surfaces_stderr(tmp_path):
    with pytest.raises(runner.ConnectorError) as ei:
        await runner.run_op("files", "read", {"config": {"root": str(tmp_path / "nope")}})
    assert "not a directory" in ei.value.stderr


async def test_timeout(tmp_path):
    with pytest.raises(runner.ConnectorError, match="timed out"):
        await runner.run_op("files", "spec", {}, timeout=0.01)


async def test_verify_and_unknown_kind(tmp_path):
    (tmp_path / "a.md").write_text("x")
    (tmp_path / ".acl.json").write_text(json.dumps({"principals": ["user:u@x.test"]}))
    r = await runner.verify("files", {"root": str(tmp_path)}, "a.md", "u@x.test")
    assert r["outcome"] == "ok" and r["content_hash"]
    assert (await runner.verify("files", {"root": str(tmp_path)}, "zz.md", "u@x.test"))["outcome"] == "missing"
    assert (await runner.verify("files", {"root": str(tmp_path)}, "a.md", "o@x.test"))["outcome"] == "denied"
    with pytest.raises(runner.ConnectorError):
        await runner.run_op("bogus", "spec", {})


class _FakeProc:
    """A connector process whose stdout is fed from `out`."""

    def __init__(self, out: bytes, rc: int = 0, err: bytes = b""):
        import asyncio

        self.returncode = None
        self._rc = rc
        self.stdout, self.stderr = asyncio.StreamReader(), asyncio.StreamReader()
        self.stdout.feed_data(out)
        self.stdout.feed_eof()
        self.stderr.feed_data(err)
        self.stderr.feed_eof()

        class In:
            def write(self, _):
                pass

            async def drain(self):
                pass

            def close(self):
                pass

        self.stdin = In()

    async def wait(self):
        self.returncode = self._rc
        return self._rc

    def kill(self):
        pass


def _fake(monkeypatch, out: bytes, **kw):
    import asyncio

    async def fake_exec(*a, **k):
        return _FakeProc(out, **kw)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)


async def test_record_text_with_unicode_line_separators_survives(monkeypatch):
    """str.splitlines() also splits on U+2028/U+0085/\\x1c; PDF text has them. Lines are split on \\n only."""
    rec = {"type": "record", "doc": {"text": "a b\x85c\x1cd\u2028e"}}
    _fake(monkeypatch, (json.dumps(rec, ensure_ascii=False) + "\n").encode())
    assert await runner.run_op("files", "read", {}) == [rec]


async def test_records_stream_to_callback(monkeypatch):
    lines = [{"type": "record", "doc": {"source_id": str(i)}} for i in range(3)] + [{"type": "checkpoint"}]
    _fake(monkeypatch, "".join(json.dumps(r) + "\n" for r in lines).encode())
    seen: list[dict] = []
    assert await runner.run_op("gdrive", "read", {}, on_record=seen.append) == []
    assert seen == lines


async def test_invalid_line_and_exit_code(monkeypatch):
    _fake(monkeypatch, b'{"type": "record"}\nnot json\n')
    with pytest.raises(runner.ConnectorError, match="invalid NDJSON"):
        await runner.run_op("files", "read", {})
    _fake(monkeypatch, b"", rc=1, err=b"HTTPStatusError: 429")
    with pytest.raises(runner.ConnectorError, match="exited 1") as ei:
        await runner.run_op("files", "read", {})
    assert "429" in ei.value.stderr
