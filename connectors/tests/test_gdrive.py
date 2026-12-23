import json

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from agentsearch_connectors import gdrive


def _sa():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    return json.dumps({"type": "service_account", "client_email": "sa@p.iam", "private_key": pem,
                       "private_key_id": "k1", "project_id": "proj-1", "client_id": "1234567890",
                       "token_uri": "https://oauth2.googleapis.com/token"})


@pytest.fixture
def api(monkeypatch):
    calls: list[httpx.Request] = []
    state: dict = {"files": [], "changes": [], "status": {}, "export_err": {}}

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        u = req.url
        if u.host == "oauth2.googleapis.com":
            body = req.content.decode()
            assert "jwt-bearer" in body
            return httpx.Response(200, json={"access_token": "tok"})
        assert req.headers["authorization"] == "Bearer tok"
        path = u.path.removeprefix("/drive/v3/")
        q = dict(u.params)
        if path == "changes/startPageToken":
            return httpx.Response(200, json={"startPageToken": "T1"})
        if path == "files":
            return httpx.Response(200, json={"files": state["files"]})
        if path == "changes":
            return httpx.Response(200, json={"changes": state["changes"], "newStartPageToken": "T2"})
        if path.endswith("/export"):
            fid = path.split("/")[1]
            if fid in state["export_err"]:
                st, reason = state["export_err"][fid]
                return httpx.Response(st, json={"error": {"code": st, "errors": [{"reason": reason}]}})
            return httpx.Response(200, text="exported " + fid)
        if path.startswith("files/"):
            fid = path.split("/")[1]
            if q.get("alt") == "media":
                return httpx.Response(200, text="media " + fid)
            st = state["status"].get(fid, 200)
            return httpx.Response(st, json={"id": fid, "modifiedTime": "t", "md5Checksum": "m", "version": "1"})
        return httpx.Response(404)

    monkeypatch.setattr(gdrive, "_transport", httpx.MockTransport(handler))
    state["calls"] = calls
    return state


CFG = lambda: {"service_account_json": _sa(), "impersonate": "admin@x.test"}


def test_principals():
    perms = [{"type": "user", "emailAddress": "A@x.test"}, {"type": "group", "emailAddress": "eng@x.test"},
             {"type": "domain", "domain": "X.test", "allowFileDiscovery": True},
             {"type": "anyone", "allowFileDiscovery": True}]
    assert gdrive.principals(perms) == ["domain:x.test", "group:eng@x.test", "public", "user:a@x.test"]
    assert gdrive.principals(None) == []


def test_domain_sharing_is_not_public():
    assert gdrive.principals([{"type": "domain", "domain": "x.test", "allowFileDiscovery": True}]) == ["domain:x.test"]


@pytest.mark.parametrize("perm", [
    {"type": "anyone", "allowFileDiscovery": False}, {"type": "anyone"},
    {"type": "domain", "domain": "x.test", "allowFileDiscovery": False}, {"type": "domain", "domain": "x.test"},
    {"type": "domain", "allowFileDiscovery": True}, {"type": "user"}, {"type": "group", "emailAddress": ""},
])
def test_link_only_and_malformed_grant_nothing(perm):
    # Link-only sharing needs the link in Drive; it must not widen to the whole workspace (or a domain).
    assert gdrive.principals([perm]) == []
    assert gdrive.principals([perm, {"type": "user", "emailAddress": "o@x.test"}]) == ["user:o@x.test"]


def test_list_requests_allow_file_discovery(api):
    api["files"] = [{"id": "f1", "name": "F", "mimeType": "text/plain", "permissions": [
        {"type": "anyone", "allowFileDiscovery": False}, {"type": "user", "emailAddress": "o@x.test"}]}]
    out = list(gdrive.read({"config": CFG()}))
    files_req = next(r for r in api["calls"] if r.url.path.endswith("/drive/v3/files"))
    assert "allowFileDiscovery" in files_req.url.params["fields"]
    assert out[0]["doc"]["acl"] == ["user:o@x.test"]


def test_initial_list_then_changes(api):
    api["files"] = [
        {"id": "f1", "name": "Doc", "mimeType": "application/vnd.google-apps.document", "webViewLink": "u1",
         "modifiedTime": "2026-01-01T00:00:00Z", "permissions": [{"type": "user", "emailAddress": "a@x.test"}]},
        {"id": "f2", "name": "t.txt", "mimeType": "text/plain", "permissions": [{"type": "anyone"}]},
        {"id": "d", "name": "dir", "mimeType": gdrive.FOLDER},
        {"id": "p", "name": "x.pdf", "mimeType": "application/pdf"},
    ]
    recs = list(gdrive.read({"config": CFG(), "checkpoint": None, "max_records": 200}))
    assert [r["doc"]["source_id"] for r in recs if r["type"] == "record"] == ["f1", "f2"]
    assert recs[0]["doc"]["text"] == "exported f1" and recs[1]["doc"]["text"] == "media f2"
    assert recs[0]["doc"]["acl"] == ["user:a@x.test"]
    cp = recs[-1]
    assert cp["done"] and cp["checkpoint"] == {"mode": "changes", "page_token": "T1", "start_token": "T1"}

    api["changes"] = [{"fileId": "f1", "removed": True},
                      {"fileId": "f2", "file": {"id": "f2", "name": "t.txt", "mimeType": "text/plain", "trashed": True}},
                      {"fileId": "f3", "file": {"id": "f3", "name": "n", "mimeType": "text/plain", "permissions": []}}]
    recs = list(gdrive.read({"config": CFG(), "checkpoint": cp["checkpoint"], "max_records": 200}))
    assert [(r["type"], r.get("source_id") or r["doc"]["source_id"]) for r in recs[:-1]] == [
        ("delete", "f1"), ("delete", "f2"), ("record", "f3")]
    assert recs[-1]["checkpoint"]["page_token"] == "T2" and recs[-1]["done"]
    changes_req = [c for c in api["calls"] if c.url.path.endswith("/changes")][0]
    assert changes_req.url.params["pageToken"] == "T1"


def test_verify(api):
    v = lambda sid: list(gdrive.verify({"config": CFG(), "source_id": sid, "user_email": "u@x.test"}))[0]
    assert v("ok1")["outcome"] == "ok"
    api["status"]["no"] = 404
    api["status"]["forbid"] = 403
    assert v("no")["outcome"] == "denied" and v("forbid")["outcome"] == "denied"
    # impersonation: the JWT assertion's subject is the verified user
    tok = [c for c in api["calls"] if c.url.host == "oauth2.googleapis.com"][0].content.decode()
    import base64
    claims = tok.split("assertion=")[1].split(".")[1]
    sub = json.loads(base64.urlsafe_b64decode(claims + "=" * (-len(claims) % 4)))["sub"]
    assert sub == "u@x.test"


def test_check(api):
    assert list(gdrive.check({"config": CFG()}))[0]["ok"] is True
    assert list(gdrive.check({"config": {"service_account_json": "{}", "impersonate": "x"}}))[0]["ok"] is False


def test_unexportable_file_is_skipped_not_fatal(api, capsys):
    doc = lambda i: {"id": i, "name": i, "mimeType": "application/vnd.google-apps.document", "permissions": []}
    api["files"] = [doc("big"), doc("ok"), doc("blocked")]
    api["export_err"] = {"big": (403, "exportSizeLimitExceeded"), "blocked": (403, "cannotExportFile")}
    recs = list(gdrive.read({"config": CFG(), "checkpoint": None, "max_records": 200}))
    assert [r["doc"]["source_id"] for r in recs if r["type"] == "record"] == ["ok"]
    assert recs[-1]["done"]
    skips = {r["source_id"]: (r["reason"], r["detail"]) for r in recs if r["type"] == "skip"}
    assert skips == {"big": ("too_large", "Google exports at most 10 MB"),
                     "blocked": ("export_refused", "403 cannotExportFile")}
    assert "cannotExportFile" in capsys.readouterr().err


def test_rate_limit_still_fails_batch(api):
    api["files"] = [{"id": "x", "name": "x", "mimeType": "application/vnd.google-apps.document"}]
    api["export_err"] = {"x": (403, "userRateLimitExceeded")}
    with pytest.raises(httpx.HTTPStatusError):
        list(gdrive.read({"config": CFG(), "checkpoint": None, "max_records": 200}))


# ---------------------------------------------------------------- ingest S slice: change detection, batching


def _downloads(api) -> list[str]:
    return [c.url.path for c in api["calls"] if c.url.path.endswith("/export") or c.url.params.get("alt") == "media"]


def _corpus(n: int) -> list[dict]:
    return [{"id": f"f{i:03}", "name": f"doc {i}", "mimeType": "application/vnd.google-apps.document",
             "modifiedTime": "2026-12-01T00:00:00Z", "version": "7",
             "permissions": [{"type": "user", "emailAddress": "a@x.test"}]} for i in range(n)]


def test_unchanged_files_are_not_downloaded(api):
    api["files"] = _corpus(5)
    first = list(gdrive.read({"config": CFG(), "checkpoint": None, "max_records": 20}))
    recs = [r for r in first if r["type"] == "record"]
    assert len(recs) == 5 and len(_downloads(api)) == 5
    known = {r["doc"]["source_id"]: r["doc"]["revision"] for r in recs}
    assert all(known.values())

    api["calls"].clear()
    again = list(gdrive.read({"config": CFG(), "checkpoint": None, "max_records": 20, "known": known}))
    assert _downloads(api) == []
    assert [r["type"] for r in again] == ["unchanged"] * 5 + ["checkpoint"]
    assert again[-1]["stats"] == {"listed": 5, "fetched": 0, "unchanged": 5, "downloaded": 0}


def test_revision_covers_content_title_and_acl():
    f = _corpus(1)[0]
    base = gdrive.revision(f)
    assert gdrive.revision({**f, "modifiedTime": "2026-12-02T00:00:00Z"}) != base
    assert gdrive.revision({**f, "version": "8"}) != base
    assert gdrive.revision({**f, "name": "renamed"}) != base
    # a permission change does not touch modifiedTime: the ACL must be part of the key
    assert gdrive.revision({**f, "permissions": [{"type": "user", "emailAddress": "b@x.test"}]}) != base
    # link-only sharing maps to no principal, so it does not force a download
    assert gdrive.revision({**f, "permissions": f["permissions"] + [{"type": "anyone"}]}) == base


def test_changed_file_is_fetched_among_unchanged(api):
    api["files"] = _corpus(3)
    known = {f["id"]: gdrive.revision(f) for f in api["files"]}
    api["files"][1] = {**api["files"][1], "version": "8"}
    out = list(gdrive.read({"config": CFG(), "checkpoint": None, "max_records": 20, "known": known}))
    assert [(r["type"], r.get("source_id") or r["doc"]["source_id"]) for r in out[:-1]] == [
        ("unchanged", "f000"), ("record", "f001"), ("unchanged", "f002")]
    assert len(_downloads(api)) == 1


def test_poisoned_file_is_skipped_not_fatal(api, monkeypatch):
    api["files"] = [{"id": i, "name": i + ".docx", "permissions": [],
                     "mimeType": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}
                    for i in ("a", "poison", "c")]
    def boom(kind, data):
        if b"poison" in data:
            raise RecursionError("extractor bug")
        return "text of " + data.decode()

    monkeypatch.setattr(gdrive.extract, "extract", boom)
    out = list(gdrive.read({"config": CFG(), "checkpoint": None, "max_records": 20}))
    assert [r["doc"]["source_id"] for r in out if r["type"] == "record"] == ["a", "c"]
    sk = [r for r in out if r["type"] == "skip"]
    assert len(sk) == 1 and sk[0]["source_id"] == "poison" and sk[0]["reason"] == "extract_failed"
    assert "RecursionError" in sk[0]["detail"] and sk[0]["revision"]
    assert out[-1]["type"] == "checkpoint" and out[-1]["done"]


def test_server_error_on_one_file_skips_it(api):
    api["files"] = [{"id": i, "name": i, "mimeType": "application/vnd.google-apps.document"} for i in ("a", "b")]
    api["export_err"] = {"a": (500, "backendErrorX")}
    out = list(gdrive.read({"config": CFG(), "checkpoint": None, "max_records": 20}))
    assert [r["type"] for r in out] == ["skip", "record", "checkpoint"]
    assert out[0]["reason"] == "fetch_failed" and out[0]["revision"] is None  # retried on the next sync


@pytest.fixture
def paged(api, monkeypatch):
    """files.list pages of pageSize over api["files"]; api["fail_page"] = n makes page n raise a 500."""
    import httpx as _h

    inner = gdrive._transport.handler

    def handler(req):
        if req.url.path.endswith("/drive/v3/files"):
            api["calls"].append(req)
            size = int(req.url.params["pageSize"])
            page = int(req.url.params.get("pageToken") or 0)
            if api.get("fail_page") == page:
                return _h.Response(500, json={"error": {"code": 500, "errors": [{"reason": "backendError"}]}})
            body = {"files": api["files"][page * size:(page + 1) * size]}
            if (page + 1) * size < len(api["files"]):
                body["nextPageToken"] = str(page + 1)
            return _h.Response(200, json=body)
        return inner(req)

    monkeypatch.setattr(gdrive, "_transport", _h.MockTransport(handler))
    return api


def test_batches_of_max_records_and_resume_after_crash(paged):
    api = paged
    api["files"] = _corpus(50)
    # batch 1: one page of 20 downloads, then stop with a checkpoint at page 1
    b1 = list(gdrive.read({"config": CFG(), "checkpoint": None, "max_records": 20}))
    assert sum(r["type"] == "record" for r in b1) == 20 and not b1[-1]["done"]
    cp1 = b1[-1]["checkpoint"]
    assert cp1["mode"] == "list" and cp1["page_token"] == "1"
    # batch 2 crashes mid-sync (Google 500 on the page): nothing is emitted past the failure; the saved checkpoint
    # is still cp1, so the retry resumes at page 1 instead of re-listing from the start
    api["fail_page"] = 1
    with pytest.raises(httpx.HTTPStatusError):
        list(gdrive.read({"config": CFG(), "checkpoint": cp1, "max_records": 20}))
    api["fail_page"] = None
    api["calls"].clear()
    rest = []
    cp = cp1
    while True:
        out = list(gdrive.read({"config": CFG(), "checkpoint": cp, "max_records": 20}))
        rest += [r["doc"]["source_id"] for r in out if r["type"] == "record"]
        cp = out[-1]["checkpoint"]
        if out[-1]["done"]:
            break
    assert rest == [f"f{i:03}" for i in range(20, 50)]  # no document of batch 1 fetched again
    assert cp["mode"] == "changes"


def test_unchanged_pages_do_not_count_against_the_batch(paged):
    api = paged
    api["files"] = _corpus(100)
    known = {f["id"]: gdrive.revision(f) for f in api["files"]}
    out = list(gdrive.read({"config": CFG(), "checkpoint": None, "max_records": 20, "known": known}))
    # one connector call lists the whole unchanged corpus (5 pages) and downloads nothing
    assert out[-1]["done"] and out[-1]["stats"]["unchanged"] == 100 and _downloads(api) == []
