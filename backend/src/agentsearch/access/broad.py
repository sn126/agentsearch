"""Which ACL entries grant unusually broad access, and which documents look sensitive (overshared-content report).

An ACL entry is *broad* when it reaches most of the workspace by construction, whatever the reach count says:
  public       the source shared it with anyone (Drive "anyone" discoverable, the files connector's default); every
               workspace member gets `public`
  domain       everyone at a domain (`domain:<d>`; granted to members of a verified domain)
  link         an organisation-wide or anonymous sharing link flagged by a connector (`link:<kind>`, e.g. `link:org`,
               `link:anyone`; connectors that cannot enumerate who holds a link map it to such a key)
  everyone     a group that by name means everybody ("Everyone", "All users", "Everyone except external users",
               "Domain Users", "all-staff@", ...)
  large_group  a group whose active members are at least `large_group_threshold(population)` users
A document is *broadly reachable* (`broad_reach`) when more than BROAD_RATIO of the active users can see it.

Sensitivity uses what the system already knows without reading content again: the fact layer's document type
(contracts, invoices, purchase orders, security assessments) and words in the title.
"""
from __future__ import annotations

import math
import re

BROAD_RATIO = 0.5  # more than half of the active users can see it
LARGE_GROUP_MIN = 10
LARGE_GROUP_FRACTION = 0.25
SENSITIVE_TYPES = ("contract", "invoice", "purchase_order", "security_assessment")
BROAD_KINDS = ("public", "domain", "link", "everyone", "large_group")

_EVERYONE = re.compile(
    r"^(everyone|everybody|all|all[-_. ]?(users|staff|employees|company|members|people|hands|personnel|org)"
    r"|everyone[-_. ]?except[-_. ]?external[-_. ]?users|domain[-_. ]?users|authenticated[-_. ]?users"
    r"|company[-_. ]?wide|whole[-_. ]?company|spo[-_]grid[-_]all[-_]users.*|c:0\(\.s\|true|c:0-\.f\|rolemanager\|spo-grid-all-users.*)$")
_TITLE_WORDS = re.compile(
    r"\b(confidential|strictly private|salar(y|ies)|payroll|compensation|bonus(es)?|contracts?|agreements?|nda|"
    r"invoices?|passports?|ssn|social security|iban|bank details|passwords?|credentials?|secrets?|"
    r"performance review|disciplinary|grievance|medical|sick leave|termination|layoffs?|redundanc(y|ies)|"
    r"merger|acquisition|m&a|board minutes|personal data|tax returns?|background check)\b", re.IGNORECASE)


def large_group_threshold(population: int) -> int:
    return max(LARGE_GROUP_MIN, math.ceil(population * LARGE_GROUP_FRACTION))


def _local_name(key: str) -> str:
    name = key.split(":", 1)[1] if ":" in key else key
    name = name.removeprefix("entra:")
    return name.split("@", 1)[0].strip().lower()


def is_everyone(key: str, display_name: str | None = None) -> bool:
    if not key.startswith("group:"):
        return False
    names = [_local_name(key)] + ([display_name.strip().lower()] if display_name else [])
    return any(_EVERYONE.match(n) for n in names if n)


def classify(key: str, *, kind: str | None = None, display_name: str | None = None, members: int | None = None,
             population: int = 0) -> str | None:
    """The broad category of one ACL entry, or None."""
    if key == "public":
        return "public"
    if key.startswith("domain:"):
        return "domain"
    if key.startswith("link:"):
        return "link"
    if is_everyone(key, display_name):
        return "everyone"
    if (kind == "group" or key.startswith("group:")) and members is not None and population > 0 \
            and members >= large_group_threshold(population):
        return "large_group"
    return None


def title_signals(title: str | None) -> list[str]:
    seen: list[str] = []
    for m in _TITLE_WORDS.finditer(title or ""):
        w = m.group(0).lower()
        if w not in seen:
            seen.append(w)
    return seen


def sensitivity(doc_type: str | None, title: str | None) -> list[dict]:
    out = [{"kind": "doc_type", "value": doc_type}] if doc_type in SENSITIVE_TYPES else []
    out += [{"kind": "title", "value": w} for w in title_signals(title)]
    return out


def score(ratio: float, signals: list[dict]) -> float:
    """Reach ratio weighted by sensitivity: a sensitive document type doubles it, each title word adds a quarter
    (at most one)."""
    w = 1.0 + (1.0 if any(s["kind"] == "doc_type" for s in signals) else 0.0)
    w += min(1.0, 0.25 * sum(1 for s in signals if s["kind"] == "title"))
    return round(ratio * w, 4)
