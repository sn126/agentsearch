"""TLS on the Postgres hop (docs/security.md "TLS"). CI's Postgres serves TLS with the image's snakeoil certificate
(CN=localhost); scripts/ci copies it out and sets AS_TEST_PG_ROOTCERT."""
import os
from pathlib import Path

import psycopg
import pytest

from agentsearch import db
from agentsearch.config import settings

pytestmark = pytest.mark.integration
ROOTCERT = os.environ.get("AS_TEST_PG_ROOTCERT")
needs_tls = pytest.mark.skipif(not ROOTCERT or not Path(ROOTCERT).exists(),
                               reason="AS_TEST_PG_ROOTCERT not set (scripts/ci sets it)")

SSL_SQL = "SELECT ssl, version FROM pg_stat_ssl WHERE pid = pg_backend_pid()"


@needs_tls
async def test_verify_full_with_the_server_ca():
    url = settings().database_url
    monkey = {"sslmode": "verify-full", "sslrootcert": ROOTCERT}
    async with await psycopg.AsyncConnection.connect(url, **monkey) as c:
        row = await (await c.execute(SSL_SQL)).fetchone()
    assert row[0] is True and row[1].startswith("TLS")


@needs_tls
async def test_wrong_ca_is_refused(tmp_path):
    """A valid CA that did not sign the server certificate: verify-full must refuse (no silent fallback)."""
    import datetime

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(now).not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True).sign(key, hashes.SHA256()))
    bogus = tmp_path / "ca.pem"
    bogus.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    with pytest.raises(psycopg.OperationalError):
        await psycopg.AsyncConnection.connect(settings().database_url, sslmode="verify-full",
                                              sslrootcert=str(bogus), connect_timeout=5)


@needs_tls
async def test_pools_use_the_configured_tls(monkeypatch):
    monkeypatch.setattr(settings(), "pg_sslmode", "verify-full")
    monkeypatch.setattr(settings(), "pg_sslrootcert", Path(ROOTCERT))
    await db.close_pools()
    try:
        async with db.system_conn() as conn:
            row = await (await conn.execute(SSL_SQL)).fetchone()
        assert row["ssl"] is True
        async with db.app_conn_no_tenant() as conn:
            assert (await (await conn.execute(SSL_SQL)).fetchone())["ssl"] is True
    finally:
        await db.close_pools()


def test_url_parameters_win_over_settings(monkeypatch):
    monkeypatch.setattr(settings(), "pg_sslmode", "verify-full")
    monkeypatch.setattr(settings(), "pg_sslrootcert", Path("/ca.pem"))
    assert db.tls_kwargs("postgresql://u@h/d") == {"sslmode": "verify-full", "sslrootcert": "/ca.pem"}
    assert db.tls_kwargs("postgresql://u@h/d?sslmode=require") == {"sslrootcert": "/ca.pem"}
