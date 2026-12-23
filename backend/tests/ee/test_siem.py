"""SIEM export (ee pack): formats (unit) and cursor/at-least-once delivery (integration, fake webhook
via httpx.MockTransport and a fake syslog TCP server on loopback)."""
import asyncio
import json

import httpx
import pytest

from agentsearch import db
from agentsearch.ee.siem import format as F
from agentsearch.ee.siem.config import SiemSettings, Sink
from agentsearch.ee.siem.exporter import export_sink
from agentsearch.ee.siem.tasks import STARTUP, TASKS

AT = "2026-12-01T10:00:00.123456Z"


def _event(**kw):
    e = {"tenant_id": "t1", "seq": 7, "at": AT, "action": "doc.read", "actor_user_id": "u1", "actor_kind": "human",
         "actor_email": "a@x.test", "actor_label": "A", "key_id": None, "query": "q", "doc_ids": ["d1"],
         "denied_count": 0, "run_id": None, "request_id": "r1", "target_type": None, "target_id": None,
         "details": None, "redacted": False, "payload_hash": "ph", "prev_hash": "prev", "entry_hash": "eh"}
    return e | kw


def test_cef_header_escaping():
    line = F.to_cef(_event(action="a|b\\c"))
    assert line.startswith("CEF:0|agentsearch|agentsearch|")
    assert "|a\\|b\\\\c|Audit event: a\\|b\\\\c|3|" in line


def test_cef_extension_escaping():
    line = F.to_cef(_event(query="x=1 \\ y\nz", actor_email="p|q@x.test"))
    assert "request=x\\=1 \\\\ y\\nz" in line
    assert "\n" not in line
    assert "suser=p|q@x.test" in line  # pipes are only special in the header
    assert "cs1Label=tenant cs1=t1 cs2Label=seq cs2=7 cs3Label=entry_hash cs3=eh" in line
    assert f"rt={F._epoch_ms(AT)}" in line


def test_cef_severity_and_target():
    line = F.to_cef(_event(denied_count=2, target_type="user", target_id="u9"))
    assert "|5|" in line and "cn1=2" in line and "cs4=user/u9" in line


def test_cef_anchor():
    a = {"type": "audit_anchor", "tenant_id": "t1", "seq": 9, "entry_hash": "eh", "at": AT}
    line = F.to_cef(a)
    assert "|audit_anchor|Audit chain anchor|1|" in line and "cs3=eh" in line


def test_syslog_framing():
    line = F.syslog_line("héllo", at=None, hostname="host name", severity=6)
    assert line.startswith("<110>1 ") and " hostname agentsearch - audit - héllo" in line
    frame = F.octet_frame(line)
    n, rest = frame.split(b" ", 1)
    assert int(n) == len(rest) == len(line.encode()) and rest.decode() == line


def test_json_batch_shape_and_redacted_flag():
    body = json.loads(F.json_batch([_event(redacted=True)], "splunk"))
    assert set(body) == {"events", "sink", "sent_at"} and body["sink"] == "splunk"
    assert body["events"][0]["redacted"] is True
    assert '"redacted":true' in F.to_cef(_event(redacted=True))


def test_config_parsing_and_secret_headers(monkeypatch):
    monkeypatch.setenv("AS_SIEM_SINKS", json.dumps([
        {"name": "s", "kind": "webhook", "url": "https://h.test/x", "headers_env": "AS_SIEM_S_HDRS"},
        {"name": "q", "kind": "syslog", "host": "h.test"}]))
    monkeypatch.setenv("AS_SIEM_S_HDRS", json.dumps({"Authorization": "Splunk sekrit"}))
    cfg = SiemSettings()
    assert cfg.batch_size == 500 and cfg.interval == "* * * * *"
    assert cfg.sinks[0].headers() == {"Authorization": "Splunk sekrit"}
    assert "sekrit" not in repr(cfg)
    assert cfg.sinks[1].port == 6514 and cfg.sinks[1].transport == "tls"
    assert TASKS[0].name == "siem_export" and len(STARTUP) == 1


@pytest.mark.integration
async def _rows(tenant_id, n, prefix="doc.read"):
    async with db.system_conn() as conn:
        for i in range(n):
            await conn.execute(
                "INSERT INTO access_log (tenant_id, actor_user_id, actor_kind, action, query) "
                "VALUES (%s, NULL, 'system', %s, %s)", (tenant_id, prefix, f"q{i}"))


class _Hook:
    def __init__(self, status=200):
        self.status, self.batches = status, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.batches.append(json.loads(request.content))
        return httpx.Response(self.status)

    def seqs(self):
        return [e["seq"] for b in self.batches for e in b["events"]]


async def _cursor(sink, tid):
    async with db.system_conn() as conn:
        return await (await conn.execute("SELECT last_seq, last_error FROM siem_cursor WHERE sink = %s AND "
                                         "tenant_id = %s", (sink, tid))).fetchone()


@pytest.mark.integration
async def test_webhook_delivery_cursor_and_at_least_once(tenant_factory):
    t = await tenant_factory()
    tid = t["tenant_id"]
    await _rows(tid, 5)
    sink = Sink(name="hook1", kind="webhook", url="http://siem.test/ingest")

    bad = _Hook(500)
    r = await export_sink(sink, tenant_ids=[tid], http_transport=httpx.MockTransport(bad))
    assert r["errors"] == 1 and r["events"] == 0
    cur = await _cursor("hook1", tid)
    assert cur["last_seq"] == 0 and cur["last_error"] == "webhook status 500"
    first = bad.seqs()
    assert first == sorted(first) and len(first) >= 5  # the t["tenant_id"] bootstrap may add rows

    ok = _Hook()
    r = await export_sink(sink, tenant_ids=[tid], http_transport=httpx.MockTransport(ok))
    assert r["errors"] == 0 and ok.seqs() == first  # same seqs redelivered
    ev = ok.batches[0]["events"][-1]
    assert ev["tenant_id"] == str(tid) and ev["redacted"] is False and ev["entry_hash"] and ev["prev_hash"]
    cur = await _cursor("hook1", tid)
    assert cur["last_seq"] == first[-1] and cur["last_error"] is None

    again = _Hook()
    await export_sink(sink, tenant_ids=[tid], http_transport=httpx.MockTransport(again))
    assert again.batches == []  # nothing new

    await _rows(tid, 3, "admin.thing")
    r = await export_sink(sink, tenant_ids=[tid], batch_size=2, http_transport=httpx.MockTransport(again))
    assert again.seqs() == list(range(first[-1] + 1, first[-1] + 4)) and len(again.batches) == 2
    assert all(len(b["events"]) <= 2 for b in again.batches)


@pytest.mark.integration
async def test_anchors_and_redaction_flag(tenant_factory):
    t = await tenant_factory()
    tid = t["tenant_id"]
    await _rows(tid, 2)
    async with db.system_conn() as conn:
        head = await (await conn.execute("SELECT seq, head_hash FROM audit_chain_head WHERE tenant_id = %s",
                                         (tid,))).fetchone()
        await conn.execute("INSERT INTO audit_anchor (tenant_id, seq, entry_hash) VALUES (%s, %s, %s)",
                           (tid, head["seq"], head["head_hash"]))
        await conn.execute("UPDATE access_log SET query = NULL WHERE tenant_id = %s AND seq = %s",
                           (tid, head["seq"]))
    sink = Sink(name="hook2", kind="webhook", url="http://siem.test/ingest")
    hook = _Hook()
    await export_sink(sink, tenant_ids=[tid], http_transport=httpx.MockTransport(hook))
    events = [e for b in hook.batches for e in b["events"]]
    anchors = [e for e in events if e.get("type") == "audit_anchor"]
    assert len(anchors) == 1 and anchors[0]["entry_hash"] == head["head_hash"]
    assert next(e for e in events if e.get("seq") == head["seq"] and "action" in e)["redacted"] is True
    again = _Hook()
    await export_sink(sink, tenant_ids=[tid], http_transport=httpx.MockTransport(again))
    assert again.batches == []
    assert (await _cursor("hook2#anchor", tid))["last_seq"] > 0


async def _read_frames(reader: asyncio.StreamReader) -> list[str]:
    data = await reader.read()
    out = []
    while data:
        n, rest = data.split(b" ", 1)
        out.append(rest[: int(n)].decode())
        data = rest[int(n):]
    return out


@pytest.mark.integration
async def test_syslog_tcp_octet_counted_cef(tenant_factory):
    t = await tenant_factory()
    tid = t["tenant_id"]
    await _rows(tid, 3)
    got: list[str] = []

    async def handle(reader, writer):
        got.extend(await _read_frames(reader))
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        sink = Sink(name="sys1", kind="syslog", host="127.0.0.1", port=port, transport="tcp", format="cef")
        r = await export_sink(sink, tenant_ids=[tid])
        assert r["errors"] == 0 and r["events"] >= 3
        await asyncio.sleep(0.1)
    finally:
        server.close()
        await server.wait_closed()
    assert len(got) == r["events"]
    assert all(m.startswith("<110>1 ") and " agentsearch - audit - CEF:0|agentsearch|" in m for m in got)
    assert any("|Audit event: doc.read|3|" in m and f"cs1={tid}" in m for m in got)
    assert (await _cursor("sys1", tid))["last_seq"] >= 3


@pytest.mark.integration
async def test_syslog_connection_refused_keeps_cursor(tenant_factory):
    t = await tenant_factory()
    tid = t["tenant_id"]
    await _rows(tid, 1)

    async def refuse(sink, timeout):
        raise ConnectionRefusedError("nope")

    sink = Sink(name="sys2", kind="syslog", host="127.0.0.1", port=1, transport="tcp")
    r = await export_sink(sink, tenant_ids=[tid], connect=refuse)
    assert r["errors"] == 1
    cur = await _cursor("sys2", tid)
    assert cur["last_seq"] == 0 and cur["last_error"] == "syslog error: ConnectionRefusedError"


# ---- Microsoft Sentinel -----------------------------------------------------------------------------------------

def _sentinel(**kw):
    return Sink(name="sent", kind="sentinel", dce_endpoint="https://dce.test.ingest.monitor.azure.com/",
                dcr_immutable_id="dcr-abc", stream_name="Custom-AgentsearchAudit_CL", tenant_id="tn1",
                client_id="cid", client_secret_env="AS_SIEM_TEST_SENT_SECRET", **kw)


class _Azure:
    def __init__(self, ingest_status=204, retry_after=None):
        self.tokens, self.posts, self.status, self.retry_after = [], [], ingest_status, retry_after

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "login.microsoftonline.com":
            self.tokens.append(request)
            return httpx.Response(200, json={"access_token": "tok-1", "expires_in": 3600})
        self.posts.append(request)
        return httpx.Response(self.status, headers={"Retry-After": self.retry_after} if self.retry_after else {})


def test_sentinel_config_validation():
    with pytest.raises(ValueError, match="sentinel needs"):
        Sink(name="x", kind="sentinel")


def test_sentinel_record_and_split():
    r = F.sentinel_record(_event(redacted=True, details={"a": 1}))
    assert r["TimeGenerated"] == AT and r["TenantId"] == "t1" and r["Seq"] == 7 and r["Redacted"] is True
    assert r["Details"] == {"a": 1} and r["DocIds"] == ["d1"] and r["EntryHash"] == "eh"
    recs = [F.sentinel_record(_event(seq=i, query="x" * 1000)) for i in range(50)]
    bodies = F.split_by_size(recs, limit=10_000)
    assert len(bodies) > 3 and all(len(b) <= 10_000 for b in bodies)
    assert [x["Seq"] for b in bodies for x in json.loads(b)] == list(range(50))


@pytest.mark.integration
async def test_sentinel_token_shape_url_cache_and_429(tenant_factory, monkeypatch):
    from agentsearch.ee.siem import transport as T
    monkeypatch.setenv("AS_SIEM_TEST_SENT_SECRET", "s3cret")
    T.clear_token_cache()
    t = await tenant_factory()
    tid = t["tenant_id"]
    await _rows(tid, 4)
    sink = _sentinel()

    bad = _Azure(429, retry_after="30")
    r = await export_sink(sink, tenant_ids=[tid], http_transport=httpx.MockTransport(bad))
    assert r["errors"] == 1
    cur = await _cursor("sent", tid)
    assert cur["last_seq"] == 0 and cur["last_error"] == "sentinel status 429 retry-after 30s"
    tok = bad.tokens[0]
    assert str(tok.url) == "https://login.microsoftonline.com/tn1/oauth2/v2.0/token"
    form = dict(x.split("=") for x in tok.content.decode().split("&"))
    assert form["grant_type"] == "client_credentials" and form["client_id"] == "cid"
    assert form["scope"] == "https%3A%2F%2Fmonitor.azure.com%2F.default" and form["client_secret"] == "s3cret"
    seqs_first = [x["Seq"] for p in bad.posts for x in json.loads(p.content)]

    ok = _Azure(204)
    r = await export_sink(sink, tenant_ids=[tid], http_transport=httpx.MockTransport(ok))
    assert r["errors"] == 0 and ok.tokens == []  # token cached across calls
    p = ok.posts[0]
    assert str(p.url) == ("https://dce.test.ingest.monitor.azure.com/dataCollectionRules/dcr-abc/streams/"
                          "Custom-AgentsearchAudit_CL?api-version=2023-01-01")
    assert p.headers["authorization"] == "Bearer tok-1" and p.headers["content-type"] == "application/json"
    body = json.loads(p.content)
    assert isinstance(body, list) and [x["Seq"] for x in body] == seqs_first
    assert body[0]["TenantId"] == str(tid) and body[0]["Type"] == "access"
    assert (await _cursor("sent", tid))["last_error"] is None
    T.clear_token_cache()
