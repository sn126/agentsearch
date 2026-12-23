"""Envelope encryption (crypto/envelope.py): binding, legacy migration, DEK rotation and the KEK rotation drill."""
import json
import uuid
from pathlib import Path

import pytest
from psycopg.types.json import Jsonb

from agentsearch import db
from agentsearch.config import settings
from agentsearch.connectors import secrets as conn_secrets
from agentsearch.crypto import envelope, kms, legacy, reencrypt

pytestmark = pytest.mark.integration


@pytest.fixture
def kek_file(tmp_path, monkeypatch):
    """An isolated local KEK for this test (the drill rotates it)."""
    f = tmp_path / "kek.json"
    kms.write_secret_file(f, kms.new_local_keyset_json())
    monkeypatch.setattr(settings(), "kms_local_keyset_file", f)
    monkeypatch.setattr(settings(), "kms_kek_uri", "local://default")
    monkeypatch.setattr(settings(), "kms_previous_kek_uris", "")
    envelope.invalidate()
    yield f
    envelope.invalidate()


async def test_round_trip_and_bindings(roles, kek_file):
    tid, other = roles["tid"], roles["other"]["tenant_id"]
    tok = await envelope.encrypt(tid, "hunter2", "connector_secret")
    assert tok.startswith("as2:") and "hunter2" not in tok
    assert await envelope.decrypt(tid, tok, "connector_secret") == "hunter2"
    with pytest.raises(envelope.SecretError):  # another field kind
        await envelope.decrypt(tid, tok, "oidc_client_secret")
    with pytest.raises(envelope.SecretError):  # another tenant
        await envelope.decrypt(other, tok, "connector_secret")
    async with db.system_conn() as conn:
        row = await (await conn.execute("SELECT wrapped_keyset, kek_uri FROM tenant_keyset WHERE tenant_id = %s",
                                        (tid,))).fetchone()
    assert row["kek_uri"] == "local://default" and b"hunter2" not in bytes(row["wrapped_keyset"])
    # a wrapped keyset copied onto another tenant's row does not open (tenant id is the associated data)
    async with db.system_conn() as conn:
        await conn.execute("INSERT INTO tenant_keyset (tenant_id, wrapped_keyset, kek_uri, primary_key_id) "
                           "SELECT %s, wrapped_keyset, kek_uri, primary_key_id FROM tenant_keyset WHERE tenant_id = %s "
                           "ON CONFLICT (tenant_id) DO UPDATE SET wrapped_keyset = EXCLUDED.wrapped_keyset",
                           (other, tid))
    envelope.invalidate()
    with pytest.raises(envelope.SecretError):
        await envelope.encrypt(other, "x", "connector_secret")


async def test_unaccepted_kek_uri_is_refused(roles, kek_file):
    tid = roles["tid"]
    await envelope.encrypt(tid, "x", "p")
    async with db.system_conn() as conn:
        await conn.execute("UPDATE tenant_keyset SET kek_uri = 'openbao://evil.test/transit/keys/k' "
                           "WHERE tenant_id = %s", (tid,))
    envelope.invalidate()
    with pytest.raises(envelope.SecretError) as e:
        await envelope.encrypt(tid, "y", "p")
    assert "does not accept" in e.value.message


async def test_legacy_fernet_values_are_reencrypted_once(roles, kek_file):
    tid = roles["tid"]
    cid = uuid.uuid4()
    old = legacy.encrypt(tid, json.dumps("legacy-pass"))
    async with db.system_conn() as conn:
        await conn.execute("INSERT INTO connector (id, tenant_id, kind, name, config) VALUES (%s, %s, 'files', 'l', %s)",
                           (cid, tid, Jsonb({"password": {"__enc": old}, "root": "/x"})))
        await conn.execute("INSERT INTO tenant_oidc (tenant_id, issuer, client_id, client_secret_enc) "
                           "VALUES (%s, 'https://idp.example.com', 'c', %s)", (tid, legacy.encrypt(tid, "oidc-s")))
        await conn.execute("INSERT INTO directory_source (tenant_id, source, config) VALUES (%s, 'entra', %s)",
                           (tid, Jsonb({"client_secret": {"__enc": legacy.encrypt(tid, json.dumps("dir-s"))},
                                        "client_id": "app"})))
    # still readable before the migration
    assert (await conn_secrets.unseal(tid, {"password": {"__enc": old}}))["password"] == "legacy-pass"
    dry = await reencrypt.reencrypt_all(dry_run=True)
    assert dry["legacy"] >= 3 and dry["rows_updated"] == 0
    out = await reencrypt.reencrypt_all()
    assert out["legacy"] >= 3 and out["remaining_legacy"] == 0 and out["undecryptable"] == 0
    async with db.system_conn() as conn:
        cfg = (await (await conn.execute("SELECT config FROM connector WHERE id = %s", (cid,))).fetchone())["config"]
        oidc = (await (await conn.execute("SELECT client_secret_enc FROM tenant_oidc WHERE tenant_id = %s",
                                          (tid,))).fetchone())["client_secret_enc"]
    assert cfg["password"]["__enc"].startswith("as2:") and cfg["root"] == "/x"
    assert oidc.startswith("as2:")
    async with db.system_conn() as conn:  # directory credentials (directory_sync) are sealed the same way
        dcfg = (await (await conn.execute("SELECT config FROM directory_source WHERE tenant_id = %s",
                                          (tid,))).fetchone())["config"]
    assert dcfg["client_secret"]["__enc"].startswith("as2:") and dcfg["client_id"] == "app"
    assert (await conn_secrets.unseal(tid, dcfg))["client_secret"] == "dir-s"
    assert (await conn_secrets.unseal(tid, cfg))["password"] == "legacy-pass"
    again = await reencrypt.reencrypt_all()
    assert again["legacy"] == 0  # idempotent
    # with AS_SECRET_KEY gone, everything still opens
    settings_key = settings().secret_key
    try:
        object.__setattr__(settings(), "secret_key", None)
        assert (await conn_secrets.unseal(tid, cfg))["password"] == "legacy-pass"
    finally:
        object.__setattr__(settings(), "secret_key", settings_key)


async def test_dek_rotation(roles, kek_file):
    tid = roles["tid"]
    before = await envelope.encrypt(tid, "v1", "p")
    r = await envelope.rotate_dek(tid)
    assert r["keys"] == 2
    assert await envelope.decrypt(tid, before, "p") == "v1"  # old data key still there
    assert await envelope.needs_reencrypt(tid, before)
    after = await envelope.encrypt(tid, "v2", "p")
    assert not await envelope.needs_reencrypt(tid, after)
    assert (await envelope.drop_old_deks(tid))["removed"] == 1
    with pytest.raises(envelope.SecretError):
        await envelope.decrypt(tid, before, "p")  # nothing re-encrypted it: gone, as documented
    assert await envelope.decrypt(tid, after, "p") == "v2"


async def test_kek_rotation_drill_local(roles, kek_file: Path):
    """Rotate the local KEK, rewrap every keyset, drop the old KEK key: all secrets still open; the old KEK
    alone opens nothing."""
    tid = roles["tid"]
    tok = await envelope.encrypt(tid, "drill", "p")
    old_kek = kek_file.read_text()
    new, _ = kms.rotate_local_keyset_json(old_kek)
    kms.write_secret_file(kek_file, new)
    envelope.invalidate()
    out = await envelope.rewrap_all(force=True)
    assert out["failed"] == [] and out["rewrapped"] >= 1
    dropped, removed = kms.drop_local_keys(kek_file.read_text())
    assert removed == 1
    kms.write_secret_file(kek_file, dropped)
    envelope.invalidate()
    assert await envelope.decrypt(tid, tok, "p") == "drill"
    kms.write_secret_file(kek_file, old_kek)  # someone holding only the old KEK
    envelope.invalidate()
    with pytest.raises(envelope.SecretError):
        await envelope.decrypt(tid, tok, "p")


async def test_kek_migration_between_uris(roles, kek_file, tmp_path, monkeypatch):
    """Move from one KEK to another (e.g. local -> a KMS): the new URI is current, the old one 'previous'."""
    tid = roles["tid"]
    tok = await envelope.encrypt(tid, "moving", "p")
    second = tmp_path / "kek2.json"
    kms.write_secret_file(second, kms.new_local_keyset_json())

    class TwoFiles(kms.LocalKek):
        def __init__(self, uri):
            path = second if uri == "local://second" else kek_file
            monkeypatch.setattr(settings(), "kms_local_keyset_file", path)
            super().__init__(uri)

    monkeypatch.setitem(kms._factories, "local", TwoFiles)
    monkeypatch.setattr(settings(), "kms_kek_uri", "local://second")
    monkeypatch.setattr(settings(), "kms_previous_kek_uris", "local://default")
    envelope.invalidate()
    out = await envelope.rewrap_all()
    assert out["rewrapped"] >= 1 and out["failed"] == []
    monkeypatch.setattr(settings(), "kms_previous_kek_uris", "")
    envelope.invalidate()
    assert await envelope.decrypt(tid, tok, "p") == "moving"
    async with db.system_conn() as conn:
        assert (await (await conn.execute("SELECT kek_uri FROM tenant_keyset WHERE tenant_id = %s",
                                          (tid,))).fetchone())["kek_uri"] == "local://second"


async def test_shred_makes_secrets_unrecoverable(roles, kek_file):
    tid = roles["tid"]
    tok = await envelope.encrypt(tid, "gone", "p")
    assert await envelope.shred(tid)
    with pytest.raises(envelope.SecretError):
        await envelope.decrypt(tid, tok, "p")
