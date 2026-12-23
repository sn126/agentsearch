"""ee KMS plugins: URI parsing, request shape, round trips through fake servers that really encrypt (and
honour the associated data), failure handling without leaking response bodies. No network: httpx.MockTransport."""
import base64
import datetime as dt
import json
import os

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from agentsearch.crypto import kms
from agentsearch.crypto.kms import KmsError
from agentsearch.ee.kms import _http
from agentsearch.ee.kms.aws import AwsKmsKek, signing_key, sigv4_headers
from agentsearch.ee.kms.azure import AzureKeyVaultKek
from agentsearch.ee.kms.gcp import GcpKmsKek
from agentsearch.ee.kms.openbao import OpenBaoKek
from agentsearch.ee.kms.pkcs11 import Pkcs11Kek

PT = b"tenant keyset bytes \x00\x01\x02"
AAD = b"tenant-a|keyset"
LEAK = "SECRET-RESPONSE-BODY-do-not-leak"


def client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def b64(b):
    return base64.b64encode(b).decode()


def seal(key: AESGCM, pt: bytes, aad: bytes) -> bytes:
    n = os.urandom(12)
    return n + key.encrypt(n, pt, aad)


def unseal(key: AESGCM, blob: bytes, aad: bytes) -> bytes:
    return key.decrypt(blob[:12], blob[12:], aad)


def fail(status=400):
    return httpx.Response(status, text=LEAK)


def check_failures(k, handler_calls):
    """Wrong AAD, and a server error, must raise KmsError whose text has no response body."""
    ct = k.encrypt(PT, AAD)
    assert k.decrypt(ct, AAD) == PT
    with pytest.raises(KmsError) as e:
        k.decrypt(ct, b"other")
    assert LEAK not in str(e.value)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for k in list(os.environ):
        if k.startswith(("AWS_", "AZURE_", "AS_KMS_", "BAO_", "VAULT_", "GOOGLE_")):
            monkeypatch.delenv(k)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIDEXAMPLE")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY")


# ------------------------------------------------------------------ AWS

ARN = "arn:aws:kms:eu-west-1:111122223333:key/1234abcd-12ab-34cd-56ef-1234567890ab"


def aws_fake(seen: list):
    key = AESGCM(AESGCM.generate_key(256))

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        body = json.loads(req.content)
        ctx = base64.b64decode(body["EncryptionContext"]["aad"])
        target = req.headers["x-amz-target"]
        if target == "TrentService.Encrypt":
            ct = seal(key, base64.b64decode(body["Plaintext"]), ctx)
            return httpx.Response(200, json={"KeyId": body["KeyId"], "CiphertextBlob": b64(ct)})
        try:
            pt = unseal(key, base64.b64decode(body["CiphertextBlob"]), ctx)
        except Exception:
            return fail()
        return httpx.Response(200, json={"Plaintext": b64(pt)})

    return handler


def test_sigv4_known_vector():
    # AWS docs "Create a signed request" example (IAM ListUsers, 2015-08-30), published signing key and signature.
    assert signing_key("wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY", "20150830", "us-east-1", "iam").hex() == (
        "c4afb1cc5771d871763a393e44b703571b55cc28424d1a5e86da6ed3c154a4b9")
    h = sigv4_headers("GET", "https://iam.amazonaws.com/?Action=ListUsers&Version=2010-05-08",
                      {"Content-Type": "application/x-www-form-urlencoded; charset=utf-8"}, b"",
                      region="us-east-1", service="iam", access_key="AKIDEXAMPLE",
                      secret_key="wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY",
                      now=dt.datetime(2015, 8, 30, 12, 36, 0, tzinfo=dt.UTC))
    assert h["authorization"] == (
        "AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/20150830/us-east-1/iam/aws4_request, "
        "SignedHeaders=content-type;host;x-amz-date, "
        "Signature=5d672d79c15b13162d9279b0855cfba6789a8edb4c82c400e06b5924a6f2b5d7")


def test_aws_malformed_uris(monkeypatch):
    for bad in ("aws-kms://", "aws-kms://arn:aws:s3:::bucket", "aws-kms://arn:aws:kms:", "aws-kms://a b"):
        with pytest.raises(KmsError):
            AwsKmsKek(bad)
    with pytest.raises(KmsError, match="region"):
        AwsKmsKek("aws-kms://1234abcd")  # a bare key id needs AWS_REGION
    monkeypatch.setenv("AWS_REGION", "us-east-2")
    assert AwsKmsKek("aws-kms://1234abcd")._region == "us-east-2"


def test_aws_request_shape_and_round_trip(monkeypatch):
    monkeypatch.setenv("AWS_SESSION_TOKEN", "session-tok")
    seen: list[httpx.Request] = []
    k = AwsKmsKek(f"aws-kms://{ARN}", client(aws_fake(seen)))
    ct = k.encrypt(PT, AAD)
    assert k.decrypt(ct, AAD) == PT
    enc, dec = seen
    assert enc.method == "POST" and str(enc.url) == "https://kms.eu-west-1.amazonaws.com/"
    assert enc.headers["content-type"] == "application/x-amz-json-1.1"
    assert enc.headers["x-amz-target"] == "TrentService.Encrypt"
    assert dec.headers["x-amz-target"] == "TrentService.Decrypt"
    auth = enc.headers["authorization"]
    assert auth.startswith("AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/")
    assert "/eu-west-1/kms/aws4_request" in auth
    assert ("SignedHeaders=content-type;host;x-amz-date;x-amz-security-token;x-amz-target," in auth)
    assert enc.headers["x-amz-security-token"] == "session-tok"
    body = json.loads(enc.content)
    assert body == {"KeyId": ARN, "Plaintext": b64(PT), "EncryptionContext": {"aad": b64(AAD)}}
    d = json.loads(dec.content)
    assert d["CiphertextBlob"] == b64(ct) and d["EncryptionContext"] == {"aad": b64(AAD)}


def test_aws_endpoint_override_and_missing_credentials(monkeypatch):
    seen: list[httpx.Request] = []
    monkeypatch.setenv("AS_KMS_AWS_ENDPOINT", "https://vpce-1.kms.eu-west-1.vpce.amazonaws.com/")
    k = AwsKmsKek(f"aws-kms://{ARN}", client(aws_fake(seen)))
    k.encrypt(PT, AAD)
    assert seen[0].url.host == "vpce-1.kms.eu-west-1.vpce.amazonaws.com"
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY")
    with pytest.raises(KmsError, match="credentials"):
        k.encrypt(PT, AAD)


def test_aws_wrong_aad_and_server_error_do_not_leak():
    k = AwsKmsKek(f"aws-kms://{ARN}", client(aws_fake([])))
    check_failures(k, None)
    bad = AwsKmsKek(f"aws-kms://{ARN}", client(lambda r: fail(500)))
    with pytest.raises(KmsError, match="HTTP 500") as e:
        bad.encrypt(PT, AAD)
    assert LEAK not in str(e.value)
    garbled = AwsKmsKek(f"aws-kms://{ARN}", client(lambda r: httpx.Response(200, json={"x": 1})))
    with pytest.raises(KmsError, match="unexpected response"):
        garbled.encrypt(PT, AAD)


def test_network_error_is_wrapped():
    def boom(req):
        raise httpx.ConnectError("secret-host-detail", request=req)

    with pytest.raises(KmsError, match="ConnectError") as e:
        AwsKmsKek(f"aws-kms://{ARN}", client(boom)).encrypt(PT, AAD)
    assert "secret-host-detail" not in str(e.value)


# ------------------------------------------------------------------ Azure

def azure_fake(seen: list, rsa_key, token_calls: list, expires_in=3600):
    pub = rsa_key.public_key()
    oaep = padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None)

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "login.microsoftonline.com":
            token_calls.append(req)
            return httpx.Response(200, json={"access_token": "az-token", "expires_in": expires_in})
        seen.append(req)
        if req.headers.get("authorization") != "Bearer az-token":
            return fail(401)
        value = _http.unb64url(json.loads(req.content)["value"], "t")
        if req.url.path.endswith("/wrapkey"):
            return httpx.Response(200, json={"kid": "k", "value": _http.b64url(pub.encrypt(value, oaep))})
        try:
            return httpx.Response(200, json={"kid": "k", "value": _http.b64url(rsa_key.decrypt(value, oaep))})
        except ValueError:
            return fail()

    return handler


@pytest.fixture
def azure_env(monkeypatch):
    monkeypatch.setenv("AZURE_TENANT_ID", "tenant-1")
    monkeypatch.setenv("AZURE_CLIENT_ID", "client-1")
    monkeypatch.setenv("AZURE_CLIENT_SECRET", "client-secret")


AZ = "azure-kv://myvault.vault.azure.net/keys/kek1/0123abcd"


def test_azure_malformed_uris():
    for bad in ("azure-kv://", "azure-kv://v.vault.azure.net/", "azure-kv://v.vault.azure.net/secrets/x",
                "azure-kv://v.vault.azure.net/keys/", "azure-kv://v.vault.azure.net/keys/a/b/c"):
        with pytest.raises(KmsError):
            AzureKeyVaultKek(bad)


def test_azure_round_trip_shape_and_token_cache(azure_env):
    seen, tokens = [], []
    rk = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    k = AzureKeyVaultKek(AZ, client(azure_fake(seen, rk, tokens)))
    ct = k.encrypt(PT, AAD)
    assert k.decrypt(ct, AAD) == PT
    wrap, unwrap = seen
    assert wrap.method == "POST"
    assert str(wrap.url) == "https://myvault.vault.azure.net/keys/kek1/0123abcd/wrapkey?api-version=7.4"
    assert unwrap.url.path == "/keys/kek1/0123abcd/unwrapkey"
    assert json.loads(wrap.content)["alg"] == "RSA-OAEP-256"
    assert len(tokens) == 1  # cached across calls
    form = dict(x.split("=") for x in tokens[0].content.decode().split("&"))
    assert form["grant_type"] == "client_credentials" and form["client_id"] == "client-1"
    assert tokens[0].url.path == "/tenant-1/oauth2/v2.0/token"
    assert "vault.azure.net" in form["scope"]
    # versionless key
    seen.clear()
    AzureKeyVaultKek("azure-kv://myvault.vault.azure.net/keys/kek1", client(azure_fake(seen, rk, tokens))
                     ).encrypt(PT, AAD)
    assert seen[0].url.path == "/keys/kek1/wrapkey"


def test_azure_aad_binding_and_errors(azure_env):
    rk = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    k = AzureKeyVaultKek(AZ, client(azure_fake([], rk, [])))
    ct = k.encrypt(PT, AAD)
    with pytest.raises(KmsError, match="associated data"):
        k.decrypt(ct, b"other")
    bad = AzureKeyVaultKek(AZ, client(lambda r: fail(500) if r.url.host != "login.microsoftonline.com"
                                      else httpx.Response(200, json={"access_token": "x"})))
    with pytest.raises(KmsError, match="HTTP 500") as e:
        bad.encrypt(PT, AAD)
    assert LEAK not in str(e.value)


def test_azure_token_refreshes_when_expired_and_needs_credentials(azure_env, monkeypatch):
    rk = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    tokens: list = []
    k = AzureKeyVaultKek(AZ, client(azure_fake([], rk, tokens, expires_in=30)))  # <60s margin: never cached
    k.encrypt(PT, AAD)
    k.encrypt(PT, AAD)
    assert len(tokens) == 2
    monkeypatch.delenv("AZURE_CLIENT_SECRET")
    with pytest.raises(KmsError, match="AZURE_CLIENT_SECRET"):
        AzureKeyVaultKek(AZ, client(azure_fake([], rk, []))).encrypt(PT, AAD)


# ------------------------------------------------------------------ GCP

GCP_KEY = "projects/p1/locations/europe-west1/keyRings/ring/cryptoKeys/kek"


def gcp_fake(seen: list, sa_pub=None, token_calls=None):
    key = AESGCM(AESGCM.generate_key(256))

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "oauth2.googleapis.com":
            form = dict(x.split("=", 1) for x in req.content.decode().split("&"))
            claims = jwt.decode(form["assertion"].replace("%2E", "."), sa_pub, algorithms=["RS256"],
                                audience="https://oauth2.googleapis.com/token")
            assert claims["iss"] == "sa@p1.iam.gserviceaccount.com" and "cloudkms" in claims["scope"]
            token_calls.append(req)
            return httpx.Response(200, json={"access_token": "gcp-token", "expires_in": 3600})
        seen.append(req)
        if req.headers.get("authorization") != "Bearer gcp-token":
            return fail(401)
        body = json.loads(req.content)
        aad = base64.b64decode(body["additionalAuthenticatedData"])
        if req.url.path.endswith(":encrypt"):
            return httpx.Response(200, json={"name": GCP_KEY, "ciphertext": b64(
                seal(key, base64.b64decode(body["plaintext"]), aad))})
        try:
            return httpx.Response(200, json={"plaintext": b64(unseal(key, base64.b64decode(body["ciphertext"]), aad))})
        except Exception:
            return fail()

    return handler


def test_gcp_malformed_uris():
    for bad in ("gcp-kms://", "gcp-kms://projects/p/locations/l/keyRings/r", "gcp-kms://keys/x",
                "gcp-kms://projects/p/locations/l/keyRings/r/cryptoKeys/"):
        with pytest.raises(KmsError):
            GcpKmsKek(bad)


def test_gcp_access_token_round_trip_and_shape(monkeypatch):
    monkeypatch.setenv("AS_KMS_GCP_ACCESS_TOKEN", "gcp-token")
    seen: list = []
    k = GcpKmsKek(f"gcp-kms://{GCP_KEY}", client(gcp_fake(seen)))
    ct = k.encrypt(PT, AAD)
    assert k.decrypt(ct, AAD) == PT
    enc, dec = seen
    assert str(enc.url) == f"https://cloudkms.googleapis.com/v1/{GCP_KEY}:encrypt"
    assert dec.url.path.endswith(":decrypt")
    assert json.loads(enc.content) == {"plaintext": b64(PT), "additionalAuthenticatedData": b64(AAD)}
    assert json.loads(dec.content) == {"ciphertext": b64(ct), "additionalAuthenticatedData": b64(AAD)}
    check_failures(k, None)


def test_gcp_service_account_jwt_exchange_and_cache(monkeypatch, tmp_path):
    rk = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = rk.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                           serialization.NoEncryption()).decode()
    f = tmp_path / "sa.json"
    f.write_text(json.dumps({"client_email": "sa@p1.iam.gserviceaccount.com", "private_key": pem,
                             "token_uri": "https://oauth2.googleapis.com/token"}))
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(f))
    seen, tokens = [], []
    k = GcpKmsKek(f"gcp-kms://{GCP_KEY}", client(gcp_fake(seen, rk.public_key(), tokens)))
    ct = k.encrypt(PT, AAD)
    assert k.decrypt(ct, AAD) == PT
    assert len(tokens) == 1
    f.write_text("not json")
    k2 = GcpKmsKek(f"gcp-kms://{GCP_KEY}", client(gcp_fake([], rk.public_key(), [])))
    with pytest.raises(KmsError, match="service-account"):
        k2.encrypt(PT, AAD)
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS")
    with pytest.raises(KmsError, match="credentials missing"):
        k2.encrypt(PT, AAD)


def test_gcp_server_error_does_not_leak(monkeypatch):
    monkeypatch.setenv("AS_KMS_GCP_ACCESS_TOKEN", "t")
    k = GcpKmsKek(f"gcp-kms://{GCP_KEY}", client(lambda r: fail(403)))
    with pytest.raises(KmsError, match="HTTP 403") as e:
        k.encrypt(PT, AAD)
    assert LEAK not in str(e.value)


# ------------------------------------------------------------------ OpenBao

def bao_fake(seen: list):
    key = AESGCM(AESGCM.generate_key(256))

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        if req.headers.get("x-vault-token") != "s.token":
            return fail(403)
        body = json.loads(req.content)
        aad = base64.b64decode(body["associated_data"])
        if "/encrypt/" in req.url.path:
            ct = "vault:v1:" + b64(seal(key, base64.b64decode(body["plaintext"]), aad))
            return httpx.Response(200, json={"data": {"ciphertext": ct}})
        try:
            pt = unseal(key, base64.b64decode(body["ciphertext"].removeprefix("vault:v1:")), aad)
        except Exception:
            return httpx.Response(400, text=LEAK)
        return httpx.Response(200, json={"data": {"plaintext": b64(pt)}})

    return handler


def test_openbao_uris():
    k = OpenBaoKek("openbao://bao.example.com:8200/transit/keys/kek", client(lambda r: fail()))
    assert k._base == "https://bao.example.com:8200/v1/transit" and k._name == "kek"
    assert OpenBaoKek("vault://bao.example.com/team/transit/keys/kek", client(lambda r: fail()))._base == (
        "https://bao.example.com/v1/team/transit")
    assert OpenBaoKek("openbao+http://127.0.0.1:8200/transit/keys/k")._base == "http://127.0.0.1:8200/v1/transit"
    assert OpenBaoKek("openbao+http://localhost/transit/keys/k")._base.startswith("http://localhost")
    for bad in ("openbao://", "openbao://h/transit", "openbao://h/keys/k", "openbao://h/transit/keys/",
                "openbao://h/transit/keys/a/b", "openbao+http://bao.example.com/transit/keys/k",
                "ftp://h/transit/keys/k"):
        with pytest.raises(KmsError):
            OpenBaoKek(bad)


def test_openbao_round_trip_shape_namespace(monkeypatch):
    monkeypatch.setenv("BAO_TOKEN", "s.token")
    monkeypatch.setenv("BAO_NAMESPACE", "ns1")
    seen: list = []
    k = OpenBaoKek("openbao://bao.example.com:8200/transit/keys/kek", client(bao_fake(seen)))
    ct = k.encrypt(PT, AAD)
    assert ct.startswith(b"vault:v1:")
    assert k.decrypt(ct, AAD) == PT
    enc, dec = seen
    assert enc.method == "POST" and str(enc.url) == "https://bao.example.com:8200/v1/transit/encrypt/kek"
    assert dec.url.path == "/v1/transit/decrypt/kek"
    assert enc.headers["x-vault-token"] == "s.token" and enc.headers["x-vault-namespace"] == "ns1"
    assert json.loads(enc.content) == {"plaintext": b64(PT), "associated_data": b64(AAD)}
    assert json.loads(dec.content) == {"ciphertext": ct.decode(), "associated_data": b64(AAD)}
    check_failures(k, None)


def test_openbao_vault_token_fallback_and_errors(monkeypatch):
    k = OpenBaoKek("vault://bao.example.com/transit/keys/kek", client(bao_fake([])))
    with pytest.raises(KmsError, match="token missing"):
        k.encrypt(PT, AAD)
    monkeypatch.setenv("VAULT_TOKEN", "wrong")
    with pytest.raises(KmsError, match="HTTP 403") as e:
        k.encrypt(PT, AAD)
    assert LEAK not in str(e.value)
    monkeypatch.setenv("VAULT_TOKEN", "s.token")
    assert k.decrypt(k.encrypt(PT, AAD), AAD) == PT


# ------------------------------------------------------------------ PKCS#11

class FakeHsm:
    def __init__(self):
        self.key = AESGCM(AESGCM.generate_key(256))
        self.ivs = []

    def gcm_encrypt(self, iv, data, aad):
        self.ivs.append(iv)
        return self.key.encrypt(iv, data, aad)

    def gcm_decrypt(self, iv, data, aad):
        return self.key.decrypt(iv, data, aad)


def test_pkcs11_round_trip_fresh_ivs_and_aad():
    hsm = FakeHsm()
    k = Pkcs11Kek("pkcs11:my token/kek-1", hsm)
    a, b = k.encrypt(PT, AAD), k.encrypt(PT, AAD)
    assert a != b and len(set(hsm.ivs)) == 2 and all(len(i) == 12 for i in hsm.ivs)
    assert a[:12] == hsm.ivs[0]
    assert k.decrypt(a, AAD) == PT
    with pytest.raises(KmsError, match="decrypt failed"):
        k.decrypt(a, b"other")
    with pytest.raises(KmsError, match="too short"):
        k.decrypt(b"short", AAD)


def test_pkcs11_uris_and_missing_library(monkeypatch):
    for bad in ("pkcs11:", "pkcs11:tok", "pkcs11:tok/", "pkcs11:/key", "pkcs11:a/b/c"):
        with pytest.raises(KmsError):
            Pkcs11Kek(bad)
    k = Pkcs11Kek("pkcs11:tok/key")  # no injected session: lazy real session, python-pkcs11 not installed or unset
    with pytest.raises(KmsError, match="python-pkcs11|AS_KMS_PKCS11"):
        k.encrypt(PT, AAD)


# ------------------------------------------------------------------ registry

def test_kek_for_resolves_ee_plugins_on_demand(monkeypatch):
    monkeypatch.setattr(_http, "TRANSPORT", httpx.MockTransport(aws_fake([])))
    k = kms.kek_for(f"aws-kms://{ARN}")
    assert isinstance(k, AwsKmsKek) and k.uri == f"aws-kms://{ARN}"
    assert k.decrypt(k.encrypt(PT, AAD), AAD) == PT
    for uri, cls in (("azure-kv://v.vault.azure.net/keys/k", AzureKeyVaultKek),
                     (f"gcp-kms://{GCP_KEY}", GcpKmsKek), ("openbao://h/transit/keys/k", OpenBaoKek),
                     ("vault://h/transit/keys/k", OpenBaoKek), ("pkcs11:t/k", Pkcs11Kek)):
        assert isinstance(kms.kek_for(uri), cls)
    assert isinstance(kms.kek_for("openbao+http://localhost:8200/transit/keys/k"), OpenBaoKek)
