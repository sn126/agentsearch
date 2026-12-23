"""Unit: who receives the `domain:<d>` principal."""
import pytest

from agentsearch.acl import member_domain


@pytest.mark.parametrize("email,kind,verified,want", [
    ("alice@acme.test", "human", ["acme.test"], "acme.test"),
    ("Alice@ACME.test", "human", [" Acme.Test "], "acme.test"),
    ("mallory@outlook.com", "human", ["acme.test"], None),       # outside address in the same workspace
    ("alice@acme.test", "human", [], None),                    # nothing verified: no domain grant at all
    ("bob@eu.acme.test", "human", ["acme.test"], None),        # no subdomain match
    ("bot@acme.test", "service", ["acme.test"], None),         # service accounts never inherit domain sharing
    ("not-an-email", "human", ["acme.test"], None),
])
def test_member_domain(email, kind, verified, want):
    assert member_domain(email, kind, verified) == want
