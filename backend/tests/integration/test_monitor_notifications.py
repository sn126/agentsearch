"""In-app monitor notifications: list across the user's monitors, readable documents only, unread until seen."""
import uuid

import httpx
import pytest

from agentsearch import db
from agentsearch.api.app import create_app

pytestmark = pytest.mark.integration


async def test_notifications_list_and_seen(tenant_factory):
    a = await tenant_factory("ann@acme.test", [])
    tid, uid, h = a["tenant_id"], a["user_id"], {"Authorization": f"Bearer {a['api_key']}"}
    cid = str(uuid.uuid4())
    async with db.system_conn() as conn:
        await conn.execute("INSERT INTO connector (id, tenant_id, kind, name) VALUES (%s, %s, 'files', 's')", (cid, tid))
        for key, title, principal in (("a", "Acme pilot", "user:ann@acme.test"), ("b", "Secret", "group:nobody")):
            await conn.execute(
                "INSERT INTO document (tenant_id, id, connector_id, source_id, title, content_hash) "
                "VALUES (%s, %s, %s, %s, %s, 'h')", (tid, f"{cid}:{key}", cid, key, title))
            await conn.execute("INSERT INTO document_acl (tenant_id, doc_id, principal) VALUES (%s, %s, %s)",
                               (tid, f"{cid}:{key}", principal))
        mid = (await (await conn.execute(
            "INSERT INTO monitor (tenant_id, user_id, query) VALUES (%s, %s, 'pilot') RETURNING id",
            (tid, uid))).fetchone())["id"]
        for key in ("a", "b"):
            await conn.execute("INSERT INTO monitor_event (tenant_id, monitor_id, doc_id, doc_version) "
                               "VALUES (%s, %s, %s, 1)", (tid, mid, f"{cid}:{key}"))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://t") as http:
        r = (await http.get("/v1/monitors/notifications", headers=h)).json()
        assert [n["title"] for n in r["notifications"]] == ["Acme pilot"]  # the unreadable match is hidden
        assert r["unread"] == 1 and r["notifications"][0]["query"] == "pilot"
        assert (await http.post("/v1/monitors/notifications/seen", headers=h)).status_code == 204
        r = (await http.get("/v1/monitors/notifications", headers=h)).json()
        assert r["unread"] == 0 and all(not n["unread"] for n in r["notifications"])
