"""LdapResolver against ldap3's in-memory mock server (MOCK_SYNC): SID lookups (objectSid and sIDHistory), kinds,
not-found vs unknown, direct members incl. primary-group members, user by email, tokenGroups. No directory server."""
import ldap3
import pytest

from agentsearch_connectors.smb.directory import DirectoryError, LdapResolver

DOM = "S-1-5-21-100-200-300"
BASE = "DC=corp,DC=example"


@pytest.fixture
def conn():
    server = ldap3.Server("fake_dc")
    c = ldap3.Connection(server, user="CN=svc,CN=Users," + BASE, password="pw", client_strategy=ldap3.MOCK_SYNC)
    s = c.strategy
    s.add_entry("CN=svc,CN=Users," + BASE, {"userPassword": "pw", "objectClass": ["user"]})
    s.add_entry(BASE, {"objectClass": ["domain"], "objectSid": DOM})
    s.add_entry(f"CN=Alice,CN=Users,{BASE}", {"objectClass": ["top", "person", "user"], "objectSid": f"{DOM}-2001",
                                              "userPrincipalName": "alice@corp.example", "mail": "alice@corp.example",
                                              "sAMAccountName": "alice", "memberOf": [f"CN=Finance,CN=Users,{BASE}"],
                                              "tokenGroups": [f"{DOM}-1101", f"{DOM}-1102"]})
    s.add_entry(f"CN=Bob,CN=Users,{BASE}", {"objectClass": ["user"], "objectSid": f"{DOM}-2002",
                                            "userPrincipalName": "bob@corp.example", "sAMAccountName": "bob",
                                            "primaryGroupID": "1101", "sIDHistory": ["S-1-5-21-7-7-7-3002"]})
    s.add_entry(f"CN=Finance,CN=Users,{BASE}", {"objectClass": ["group"], "objectSid": f"{DOM}-1101",
                                                "sAMAccountName": "Finance"})
    s.add_entry(f"CN=Ops,CN=Users,{BASE}", {"objectClass": ["group"], "objectSid": f"{DOM}-1103",
                                            "memberOf": [f"CN=Finance,CN=Users,{BASE}"], "sAMAccountName": "Ops"})
    s.add_entry(f"CN=FILES01,CN=Computers,{BASE}", {"objectClass": ["user", "computer"], "objectSid": f"{DOM}-3001"})
    s.add_entry(f"CN=S-1-5-21-9-9-9-5,CN=ForeignSecurityPrincipals,{BASE}",
                {"objectClass": ["foreignSecurityPrincipal"], "objectSid": "S-1-5-21-9-9-9-5",
                 "memberOf": [f"CN=Finance,CN=Users,{BASE}"]})
    c.bind()
    return c


def test_resolve_kinds(conn):
    r = LdapResolver({"ldap_base_dn": BASE}, connection=conn)
    assert r.domain_sids() == {DOM}
    a = r.resolve(f"{DOM}-2001")
    assert (a.kind, a.upn, a.mail) == ("user", "alice@corp.example", "alice@corp.example")
    assert r.resolve(f"{DOM}-1101").kind == "group"
    assert r.resolve(f"{DOM}-3001").kind == "computer"
    assert r.resolve("S-1-5-21-9-9-9-5").kind == "unknown"  # foreign security principal
    assert r.resolve(f"{DOM}-9999").kind == "not_found"  # deleted account of our domain
    assert r.resolve("S-1-5-21-4-4-4-1").kind == "unknown"  # another domain we cannot see
    hist = r.resolve("S-1-5-21-7-7-7-3002")  # matched through sIDHistory
    assert hist.kind == "user" and hist.upn == "bob@corp.example" and hist.sid == f"{DOM}-2002"


def test_members_include_primary_group_and_foreign(conn):
    r = LdapResolver({"ldap_base_dn": BASE}, connection=conn)
    got = {(m.sid, m.kind) for m in r.members(f"{DOM}-1101")}
    assert got == {(f"{DOM}-2001", "user"), (f"{DOM}-2002", "user"), (f"{DOM}-1103", "group"),
                   ("S-1-5-21-9-9-9-5", "unknown")}


def test_user_by_email_and_token(conn):
    r = LdapResolver({"ldap_base_dn": BASE}, connection=conn)
    assert r.user_by_email("alice@corp.example").sid == f"{DOM}-2001"
    assert r.user_by_email("nobody@corp.example") is None
    assert r.token_groups(f"{DOM}-2001") == {f"{DOM}-1101", f"{DOM}-1102"}
    assert r.sid_history(f"{DOM}-2002") == {"S-1-5-21-7-7-7-3002"}


def test_partial_group_deny_fails_closed(conn):
    from agentsearch_connectors.smb import acl as aclmod
    from agentsearch_connectors.smb import sd as sdmod
    m = aclmod.Mapper(LdapResolver({"ldap_base_dn": BASE}, connection=conn), aclmod.Policy())
    r = m.map(sdmod.SecurityDescriptor(dacl=[sdmod.deny(f"{DOM}-1101")]))
    assert r.deny == {f"group:ad:{DOM}-1101", "public"}  # Finance holds a foreign member


def test_search_failure_raises(conn):
    r = LdapResolver({"ldap_base_dn": BASE}, connection=conn)
    conn.unbind()
    with pytest.raises(DirectoryError):
        r.resolve(f"{DOM}-2001")


def test_bind_failure_is_a_directory_error():
    with pytest.raises(DirectoryError):
        LdapResolver({"ldap_url": "ldap://127.0.0.1:1", "ldap_user": "x", "ldap_password": "y",
                      "ldap_starttls": False})
