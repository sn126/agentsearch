"""Workspace context for the agent's system prompt: whose documents these are.

Without it the model guesses what the workspace's own name means. The block names the
workspace slug, its email domain(s) and the kinds of connected sources. Short, deterministic for a run (stable
prompt-cache prefix), and holds no secrets: no connector config, no user names or addresses.
"""
import re
from collections import Counter
from typing import Any

# mailbox providers: a member's address there says nothing about the organisation
PUBLIC_MAIL = {f"{name}.com" for name in (
    "gmail", "googlemail", "outlook", "hotmail", "live", "msn", "yahoo", "icloud", "me", "mac", "aol",
    "protonmail", "gmx", "yandex", "zoho", "fastmail", "hey", "mail", "qq", "163")} | {
    "proton.me", "gmx.de"}
KIND_LABELS = {"gdrive": "Google Drive", "files": "a shared file folder", "sharepoint": "SharePoint and OneDrive",
               "smb": "Windows file shares"}
MAX_DOMAINS = 3
_DOMAIN = re.compile(r"^[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?$")
_SLUG = re.compile(r"[^a-z0-9-]")


def org_domains(verified: list[str], emails: list[str]) -> list[str]:
    """Verified domains first; else the most common non-mailbox-provider domains of human members."""
    out = [d.strip().lower() for d in verified if _DOMAIN.match(d.strip().lower() or "-")]
    if out:
        return list(dict.fromkeys(out))[:MAX_DOMAINS]
    counts = Counter(e.rsplit("@", 1)[1].strip().lower() for e in emails if "@" in e)
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return [d for d, _ in ranked if d not in PUBLIC_MAIL and _DOMAIN.match(d)][:MAX_DOMAINS]


def format_context(slug: str, domains: list[str], kinds: list[str]) -> str:
    slug = _SLUG.sub("", (slug or "").lower())[:40]
    if not slug:
        return ""
    facts = []
    if domains:
        facts.append(("email domain " if len(domains) == 1 else "email domains ") + ", ".join(domains))
    labels = [KIND_LABELS.get(k, k) for k in dict.fromkeys(kinds) if k]
    if labels:
        facts.append("documents from " + ", ".join(labels))
    head = f"You are answering for the workspace '{slug}'" + (f" ({'; '.join(facts)})" if facts else "") + "."
    return (f"Workspace:\n{head} The documents belong to this organisation: \"we\", \"us\", \"our company\" and the "
            f"workspace name refer to it unless the user says otherwise. Do not guess at other organisations with a "
            f"similar name.")


async def workspace_context(tenant_id: Any) -> str:
    """The workspace block for `tenant_id`, or "" if the tenant is unknown. Reads on the tenant's RLS connection."""
    from agentsearch import db

    async with db.tenant_conn(tenant_id) as conn:
        t = await (await conn.execute("SELECT name, verified_domains FROM tenant WHERE id = %s",
                                      (str(tenant_id),))).fetchone()
        if t is None:
            return ""
        users = await (await conn.execute("SELECT email FROM app_user WHERE kind = 'human'")).fetchall()
        conns = await (await conn.execute(
            "SELECT DISTINCT kind FROM connector WHERE status = 'active' ORDER BY kind")).fetchall()
    return format_context(t["name"], org_domains(list(t["verified_domains"] or []), [u["email"] for u in users]),
                          [c["kind"] for c in conns])
