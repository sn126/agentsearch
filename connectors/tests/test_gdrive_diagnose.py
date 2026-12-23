"""gdrive `diagnose`: each Google error becomes a message and a fix."""
import json

import httpx
import pytest
from test_gdrive import _sa

from agentsearch_connectors import gdrive


def cfg(**over):
    return {"service_account_json": _sa(), "impersonate": "admin@x.test", **over}


@pytest.fixture
def google(monkeypatch):
    st = {"token": (200, {"access_token": "tok"}), "files": (200, {"files": []}), "drives": (200, {"id": "d1"}),
          "calls": []}

    def handler(req: httpx.Request) -> httpx.Response:
        st["calls"].append(req)
        if req.url.host == "oauth2.googleapis.com":
            code, body = st["token"]
            return httpx.Response(code, json=body)
        assert req.headers["authorization"] in ("Bearer tok", "Bearer oauth-at")
        path = req.url.path.removeprefix("/drive/v3/")
        code, body = st["drives" if path.startswith("drives/") else "files"]
        return httpx.Response(code, json=body)

    monkeypatch.setattr(gdrive, "_transport", httpx.MockTransport(handler))
    return st


def run(config):
    recs = list(gdrive.diagnose({"config": config}))
    assert all(r["type"] == "diagnostic" for r in recs)
    return {r["id"]: r for r in recs}, [r["id"] for r in recs]


def test_all_ok_and_shared_drive_skipped_without_id(google):
    d, order = run(cfg())
    assert order == ["key_format", "token", "drive_api", "shared_drive"]
    assert [d[i]["status"] for i in order] == ["ok", "ok", "ok", "skipped"]
    assert "proj-1" in d["key_format"]["message"]
    assert list(gdrive.check({"config": cfg()}))[0]["ok"] is True
    d, _ = run(cfg(drive_id="d1"))
    assert d["shared_drive"]["status"] == "ok"


@pytest.mark.parametrize("raw,needle", [
    ("not json", "not JSON"),
    (json.dumps({"type": "authorized_user"}), "type is not service_account"),
    (json.dumps({"type": "service_account", "client_email": "a"}), "missing private_key, project_id, client_id"),
])
def test_key_format(google, raw, needle):
    d, order = run(cfg(service_account_json=raw))
    assert d["key_format"]["status"] == "fail" and needle in d["key_format"]["message"]
    assert d["key_format"]["message"].startswith("This is not a service account key file")
    assert d["key_format"]["fix"]["url"] == "https://console.cloud.google.com/iam-admin/serviceaccounts/create"
    assert [d[i]["status"] for i in order[1:]] == ["skipped"] * 3
    assert google["calls"] == []  # nothing sent to Google


def test_unauthorized_client_is_pending(google):
    google["token"] = (401, {"error": "unauthorized_client", "error_description":
                             "Client is unauthorized to retrieve access tokens using this method, or client not "
                             "authorized for any of the scopes requested."})
    d, _ = run(cfg())
    t = d["token"]
    assert t["status"] == "pending"
    assert "client ID 1234567890" in t["message"] and "up to 24 hours" in t["message"]
    assert t["fix"]["url"] == "https://admin.google.com/ac/owl/domainwidedelegation"
    assert d["drive_api"]["status"] == "skipped" and d["shared_drive"]["status"] == "skipped"
    c = list(gdrive.check({"config": cfg()}))[0]
    assert c["ok"] is False and "client ID" in c["message"]


def test_invalid_user(google):
    google["token"] = (400, {"error": "invalid_grant", "error_description": "Invalid email or User ID"})
    d, _ = run(cfg())
    assert d["token"]["status"] == "fail"
    assert d["token"]["message"] == "admin@x.test is not a user in your Google Workspace"


@pytest.mark.parametrize("desc", ["Invalid JWT Signature.", "Key not found", "key is disabled"])
def test_key_deleted(google, desc):
    google["token"] = (400, {"error": "invalid_grant", "error_description": desc})
    d, _ = run(cfg())
    assert d["token"]["message"] == "This key was deleted or disabled; create a new one"
    assert "project=proj-1" in d["token"]["fix"]["url"]


def test_other_token_error_passthrough(google):
    google["token"] = (400, {"error": "invalid_scope", "error_description": "bad scope"})
    d, _ = run(cfg())
    assert d["token"]["status"] == "fail" and "invalid_scope" in d["token"]["message"] \
        and "bad scope" in d["token"]["message"]


@pytest.mark.parametrize("body", [
    {"error": {"code": 403, "message": "Google Drive API has not been used in project 123 before or it is disabled.",
               "errors": [{"reason": "accessNotConfigured"}], "status": "PERMISSION_DENIED"}},
    {"error": {"code": 403, "message": "disabled", "status": "PERMISSION_DENIED",
               "details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "SERVICE_DISABLED"}]}},
])
def test_drive_api_off(google, body):
    google["files"] = (403, body)
    d, _ = run(cfg())
    assert d["drive_api"]["status"] == "fail"
    assert d["drive_api"]["message"] == "The Drive API is off for project proj-1"
    assert d["drive_api"]["fix"]["url"] == \
        "https://console.cloud.google.com/apis/library/drive.googleapis.com?project=proj-1"
    assert d["shared_drive"]["status"] == "skipped"


def test_drive_api_other_403_passthrough(google):
    google["files"] = (403, {"error": {"code": 403, "message": "Rate limit", "errors": [{"reason": "rateLimit"}]}})
    d, _ = run(cfg())
    assert d["drive_api"]["status"] == "fail" and "403" in d["drive_api"]["message"] \
        and "Rate limit" in d["drive_api"]["message"]


def test_shared_drive_not_found(google):
    google["drives"] = (404, {"error": {"code": 404, "message": "Shared drive not found: d9"}})
    d, _ = run(cfg(drive_id="d9"))
    assert d["shared_drive"]["status"] == "fail"
    assert d["shared_drive"]["message"] == "Shared drive not found, or admin@x.test is not a member"


def test_oauth_checks_use_the_access_token(google):
    d, order = run({"access_token": "oauth-at"})
    assert order == ["token", "drive_api"] and all(d[i]["status"] == "ok" for i in order)
    assert not [c for c in google["calls"] if c.url.host == "oauth2.googleapis.com"]
    google["files"] = (401, {"error": {"code": 401, "message": "Invalid Credentials"}})
    d, _ = run({"access_token": "oauth-at"})
    assert d["drive_api"]["message"] == "Access was revoked; reconnect"


def test_oauth_read_and_verify(google):
    google["files"] = (200, {"files": []})
    recs = list(gdrive.read({"config": {"access_token": "oauth-at"}, "checkpoint": {"mode": "list"},
                             "max_records": 10}))
    assert recs[-1]["type"] == "checkpoint"
    v = list(gdrive.verify({"config": {"access_token": "oauth-at"}, "source_id": "f", "user_email": "u@x.test"}))
    assert v == [{"type": "verify", "outcome": "unsupported", "content_hash": None}]
