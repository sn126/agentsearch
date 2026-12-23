"""Entity aliases from extracted party names: normalisation and content-independent rule merges (no graph DB).

Two organisation names are the same entity when (rule_match):
  - their normalised forms are equal (case, punctuation, '&' = 'and', trailing legal suffixes: "Ivybridge Pharmacy
    Group Ltd." = "Ivybridge Pharmacy Group");
  - one is an acronym of the other ("IPG" = Ivybridge Pharmacy Group, "BHS" = Brackenfield Health Systems, "NRHT" =
    Northcastle Regional Hospital Trust); the acronym is written in capitals, 2-6 letters;
  - the tokens of the shorter are a subset of the longer's and they share a distinctive first token ("Fenmoor
    Mutual" = "Fenmoor Insurance Mutual", "Brackenfield" = "Brackenfield Health Systems").
These rules look only at the two strings, never at document content, so a merge means the same for every user.
Clusters are recomputed per request over the names the asking user can see (query.py), so a name that only occurs
in documents the user cannot read never bridges two visible names. The stored `entity_alias` table (store.py) is
the tenant-wide closure, used for candidate lookup and by admins; it carries no document content.
"""
from __future__ import annotations

import re
from collections import defaultdict

from agentsearch.facts import normalize as N

GENERIC_FIRST = {"the", "first", "national", "american", "united", "general", "global", "international", "new",
                 "north", "south", "east", "west", "central", "royal", "city", "county", "state", "bank", "group",
                 "health", "healthcare", "data", "digital", "capital", "medical", "university", "hospital", "my", "our"}
STOP_INITIALS = {"and", "of", "the", "for", "&"}


def initials(norm: str, with_and: bool = False) -> str:
    toks = norm.split()
    return "".join(t[0] for t in toks if with_and or t not in STOP_INITIALS)


def _acronym(raw: str) -> str | None:
    s = N.nfkc(raw).strip().rstrip(".")
    s = re.sub(r"\b(?:Inc|Ltd|LLC|LLP|PLC|plc|GmbH|Corp)\.?$", "", s).strip(" ,.")
    if re.fullmatch(r"[A-Z][A-Z&]{1,5}", s):
        return s.replace("&", "").lower()
    return None


def rule_match(a: str, b: str) -> bool:
    na, nb = N.name_norm(a), N.name_norm(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    for x, _nx, ny in ((a, na, nb), (b, nb, na)):
        ac = _acronym(x)
        if ac and len(ny.split()) >= 2 and ac in (initials(ny), initials(ny, with_and=True)):
            return True
    ta, tb = na.split(), nb.split()
    short, long_ = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    return bool(short[0] == long_[0] and len(short[0]) >= 4 and short[0] not in GENERIC_FIRST and set(short) <= set(long_))


class UnionFind:
    def __init__(self) -> None:
        self.p: dict[str, str] = {}

    def find(self, x: str) -> str:
        self.p.setdefault(x, x)
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def union(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[max(ra, rb)] = min(ra, rb)


def clusters(names: list[str]) -> dict[str, str]:
    """name -> cluster id (the smallest normalised name of its cluster). Blocking: names meet only if they share a
    first token or one's acronym equals the other's initials."""
    uf = UnionFind()
    by_norm: dict[str, list[str]] = defaultdict(list)
    for n in dict.fromkeys(names):
        k = N.name_norm(n)
        if k:
            by_norm[k].append(n)
            uf.find(k)
    blocks: dict[str, list[str]] = defaultdict(list)
    for k, raws in by_norm.items():
        blocks["f:" + k.split()[0]].append(k)
        if len(k.split()) >= 2:
            blocks["i:" + initials(k)].append(k)
            blocks["i:" + initials(k, True)].append(k)
        for r in raws:
            ac = _acronym(r)
            if ac:
                blocks["i:" + ac].append(k)
    for ks in blocks.values():
        ks = list(dict.fromkeys(ks))
        for i in range(len(ks)):
            for j in range(i + 1, len(ks)):
                a, b = ks[i], ks[j]
                if uf.find(a) == uf.find(b):
                    continue
                if any(rule_match(x, y) for x in by_norm[a] for y in by_norm[b]):
                    uf.union(a, b)
    return {n: uf.find(N.name_norm(n)) for ns in by_norm.values() for n in ns}


def display_name(names: list[str]) -> str:
    """The cluster's name to show: the fullest form (most tokens, then longest)."""
    return max(names, key=lambda n: (len(N.name_tokens(n, drop_suffixes=False)), len(n), n))


def domain_stems(domains: list[str]) -> list[str]:
    out = []
    for d in domains or []:
        label = d.strip().lower().split(".")[0]
        if len(label) >= 3:
            out.append(label)
    return out


def detect_self(cluster_of: dict[str, str], doc_counts: dict[str, int], configured: list[str] | None = None,
                domains: list[str] | None = None) -> str | None:
    """The workspace's own organisation's cluster id: configured names first; else the cluster whose names start
    with a verified email domain's label (tallowmere.test -> "Tallowmere ..."); else the cluster that is a party to
    the most documents, if it is a party to at least 40 % of documents with parties."""
    if configured:
        for n in configured:
            k = N.name_norm(n)
            for name, c in cluster_of.items():
                if N.name_norm(name) == k or rule_match(name, n):
                    return c
    stems = domain_stems(domains or [])
    if stems:
        hits: dict[str, int] = defaultdict(int)
        for name, c in cluster_of.items():
            toks = N.name_tokens(name)
            if toks and toks[0] in stems:
                hits[c] += doc_counts.get(name, 1)
        if hits:
            return max(hits, key=lambda c: hits[c])
    if not doc_counts:
        return None
    per_cluster: dict[str, int] = defaultdict(int)
    for name, n in doc_counts.items():
        if name in cluster_of:
            per_cluster[cluster_of[name]] += n
    if not per_cluster:
        return None
    best = max(per_cluster, key=lambda c: per_cluster[c])
    total = doc_counts.get("__docs__", 0)
    return best if total and per_cluster[best] >= 0.4 * total else None


def person_match(query: str, name: str) -> bool:
    """A person query matches a name when all its tokens are in the name ("Samir" or "Achterberg" or the full
    name)."""
    q, n = N.person_tokens(query), set(N.person_tokens(name))
    return bool(q) and all(t in n for t in q)
