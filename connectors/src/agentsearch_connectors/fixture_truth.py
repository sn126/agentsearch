"""Ground truth of the connector leak fixtures (test support): which files each fixture user can open in the source
itself, computed with the source's own semantics, independent of the connector's mapping.

  python -m agentsearch_connectors.fixture_truth smb <fixture.json>         -> {"<user>": [source ids]}
  python -m agentsearch_connectors.fixture_truth sharepoint <fixture.json>  -> {"<user oid>": [source ids]}

SMB: the Windows access check for FILE_READ_DATA on each file's materialised DACL (FixtureFs) with the user's
token: user SID (+ SID history), transitive AD groups, Everyone, Authenticated Users, NETWORK and Domain Users.
SharePoint: fake_graph.Tenant.can_read (effective permissions, nested Entra groups, site groups, links).
"""
from __future__ import annotations

import json
import sys

from agentsearch_connectors.smb import acl as aclmod
from agentsearch_connectors.smb import sd as sdmod
from agentsearch_connectors.smb.directory import StaticResolver
from agentsearch_connectors.smb.fs import FixtureFs


def smb_token(fixture: dict, user: str) -> set[str]:
    u = fixture["users"][user]
    if not u.get("sid"):
        return set()  # not a domain account: cannot open anything on the file server
    d = fixture["directory"]
    res = StaticResolver(d)
    sids = {u["sid"], *(d["objects"].get(u["sid"], {}).get("sid_history") or [])}
    token = set(sids)
    for s in sids:
        token |= res.token_groups(s)
    token |= {aclmod.EVERYONE, aclmod.AUTHENTICATED_USERS, aclmod.NETWORK}
    token |= {f"{dom}-513" for dom in d.get("domain_sids") or []}
    return token


def smb_truth(fixture: dict) -> dict[str, list[str]]:
    fs = FixtureFs(fixture["fs"])
    files = [rel for rel, (node, _) in fs.nodes.items() if "children" not in node and "/" in rel]
    out = {}
    for user in fixture["users"]:
        token = smb_token(fixture, user)
        out[user] = sorted(f for f in files if token and aclmod.windows_can_read(sdmod.parse(fs.read_sd(f)), token))
    return out


def sharepoint_truth(fixture: dict) -> dict[str, list[str]]:
    from agentsearch_connectors.sharepoint.fake_graph import Tenant

    t = Tenant(fixture)
    return {u: t.truth(u) for u in t.users}


def main(argv: list[str]) -> int:
    kind, path = argv[0], argv[1]
    with open(path) as f:
        fixture = json.load(f)
    print(json.dumps(smb_truth(fixture) if kind == "smb" else sharepoint_truth(fixture)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
