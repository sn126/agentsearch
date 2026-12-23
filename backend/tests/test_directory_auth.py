"""Directory client credentials (identity/directory/auth.py) against mock token endpoints: no network."""
import json
import time
from urllib.parse import parse_qs

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from agentsearch.identity.directory import auth
from agentsearch.identity.directory.entra import EntraDirectory
from agentsearch.identity.directory.google import SCOPES, GoogleDirectory


def test_config_is_checked():
    with pytest.raises(auth.ConfigError, match="client_secret"):
        auth.check_config("entra", {"azure_tenant": "t", "client_id": "c"})
    with pytest.raises(auth.ConfigError, match="unknown"):
        auth.check_config("okta", {})
    auth.check_config("entra", {"azure_tenant": "t", "client_id": "c", "client_secret": "s"})


async def test_entra_client_credentials_token_is_cached():
    hits = []

    def handler(req: httpx.Request) -> httpx.Response:
        hits.append(req)
        form = {k: v[0] for k, v in parse_qs(req.content.decode()).items()}
        assert req.url.path == "/contoso/oauth2/v2.0/token" and form["grant_type"] == "client_credentials"
        assert form["scope"] == "https://graph.microsoft.com/.default" and form["client_secret"] == "s"
        return httpx.Response(200, json={"access_token": "tok-1", "expires_in": 3600})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        src = auth.build_source("entra", {"azure_tenant": "contoso", "client_id": "app", "client_secret": "s"}, c)
        assert isinstance(src, EntraDirectory)
        assert await src.token() == "tok-1" and await src.token() == "tok-1"
    assert len(hits) == 1


async def test_google_service_account_assertion_impersonates_the_admin():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    sa = {"private_key": pem, "client_email": "sa@proj.iam.example", "token_uri": "https://tokens.example/token"}

    def handler(req: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(req.content.decode()).items()}
        claims = jwt.decode(form["assertion"], key.public_key(), algorithms=["RS256"],
                            audience="https://tokens.example/token")
        assert claims["iss"] == "sa@proj.iam.example" and claims["sub"] == "admin@corp.test"
        assert claims["scope"].split() == list(SCOPES) and claims["exp"] > time.time()
        return httpx.Response(200, json={"access_token": "g-tok", "expires_in": 3600})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        src = auth.build_source("google", {"service_account_json": json.dumps(sa), "admin_email": "admin@corp.test"}, c)
        assert isinstance(src, GoogleDirectory) and src.customer == "my_customer"
        assert await src.token() == "g-tok"
    with pytest.raises(auth.ConfigError, match="service account"):
        auth.google_token(httpx.AsyncClient(), {"service_account_json": "{}", "admin_email": "a@b.test"})
