"""ID token validation (sso.validate_id_token) with locally minted tokens and a stubbed JWKS: no network."""
import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from agentsearch import sso

ISS, AUD, NONCE, URI = "https://idp.test/realm", "client-1", "nonce-1", "https://idp.test/jwks"


def _key(kid):
    k = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = jwt.algorithms.RSAAlgorithm.to_jwk(k.public_key(), as_dict=True) | {"kid": kid, "use": "sig", "alg": "RS256"}
    return k, jwk


KEY, JWK = _key("k1")
KEY2, JWK2 = _key("k2")


def mint(key=KEY, kid="k1", alg="RS256", **over):
    now = int(time.time())
    claims = {"iss": ISS, "aud": AUD, "sub": "u1", "exp": now + 300, "iat": now, "nonce": NONCE} | over
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, key, algorithm=alg, headers={"kid": kid} if kid else None)


@pytest.fixture(autouse=True)
def jwks(monkeypatch):
    published = {"keys": [JWK]}
    fetches = []

    async def fetch(uri):
        fetches.append(uri)
        now = time.monotonic()
        sso._jwks[uri] = (now + 3600, now, published)
        return published

    sso._jwks.clear()
    monkeypatch.setattr(sso, "_fetch_jwks", fetch)
    yield {"published": published, "fetches": fetches}
    sso._jwks.clear()


async def check(token, nonce=NONCE):
    return await sso.validate_id_token(token, issuer=ISS, client_id=AUD, nonce=nonce, jwks_uri=URI)


async def reject(token, nonce=NONCE):
    with pytest.raises(sso.SsoError) as e:
        await check(token, nonce)
    assert e.value.code == "token_invalid"
    return e.value.message


async def test_valid_token():
    assert (await check(mint()))["sub"] == "u1"
    assert (await check(mint(aud=[AUD, "other"], azp=AUD)))["sub"] == "u1"


async def test_alg_none_and_hmac_are_rejected():
    unsigned = jwt.encode({"iss": ISS, "aud": AUD, "sub": "u", "exp": int(time.time()) + 60,
                           "iat": int(time.time()), "nonce": NONCE}, None, algorithm="none")
    assert "not accepted" in await reject(unsigned)
    # HS256 signed with the public key material (classic key-confusion attack)
    assert "not accepted" in await reject(mint(key="x" * 64, alg="HS256"))


async def test_claims_are_checked():
    await reject(mint(iss="https://evil.test/realm"))
    await reject(mint(aud="someone-else"))
    await reject(mint(exp=int(time.time()) - 3600))
    await reject(mint(iat=int(time.time()) + 3600))  # issued in the future
    await reject(mint(iat=int(time.time()) - 7200, exp=int(time.time()) + 600))  # stale
    await reject(mint(azp="someone-else"))
    await reject(mint(aud=[AUD, "other"]))  # several audiences need azp
    assert "nonce" in await reject(mint(), nonce="different")
    await reject(mint(nonce=None))
    await reject(mint(exp=None))
    await reject(mint(iat=None))
    await reject(mint(key=KEY2))  # kid k1 but signed by another key: bad signature
    await reject("not.a.jwt")


async def test_unknown_kid_refetches_once_then_fails(jwks):
    jwks["published"]["keys"] = [JWK]
    await check(mint())
    n = len(jwks["fetches"])
    # rotation: the IdP now publishes k2; a token with kid k2 triggers one refetch
    jwks["published"]["keys"] = [JWK, JWK2]
    sso._jwks[URI] = (time.monotonic() + 3600, time.monotonic() - 60, {"keys": [JWK]})
    assert (await check(mint(key=KEY2, kid="k2")))["sub"] == "u1"
    assert len(jwks["fetches"]) == n + 1
    # an unknown kid right after a fetch does not refetch again (rate limited) and fails
    assert "does not publish" in await reject(mint(key=KEY2, kid="nope"))
    assert len(jwks["fetches"]) == n + 1


async def test_symmetric_keys_in_jwks_are_ignored(jwks):
    jwks["published"]["keys"] = [{"kty": "oct", "kid": "k1", "k": "c2VjcmV0", "use": "sig"}]
    sso._jwks.clear()
    await reject(mint())


def test_return_to_and_issuer_checks():
    assert sso.safe_return_to("/research?x=1") == "/research?x=1"
    for bad in (None, "", "chat", "//evil.test", "/\\evil", "https://evil.test", "/a\nb"):
        assert sso.safe_return_to(bad) == "/chat"
    assert sso.check_issuer("https://login.example.com/tenant/v2.0/") == "https://login.example.com/tenant/v2.0"
    assert sso.check_issuer("http://localhost:8085/x") == "http://localhost:8085/x"
    for bad in ("http://idp.example.com", "https://169.254.169.254/x", "https://u:p@idp.example.com",
                "https://idp.example.com/?a=1", "ftp://idp.example.com", "not a url"):
        with pytest.raises(sso.SsoError):
            sso.check_issuer(bad)
