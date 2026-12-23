"""Pure sentence splitting and excerpt selection. No I/O."""
import re
from collections.abc import Sequence

TOKENS_PER_WORD = 1.3
BUDGETS = {"fast": 120, "balanced": 250, "deep": 500}
ELLIPSIS = " … "

_SENT_RE = re.compile(r"(?<=[.!?])[\"')\]]*\s+(?=[\"'(\[]*[A-Z0-9])|\n{2,}|\n(?=\s*(?:[-*#]|\d+[.)])\s)")


def est_tokens(text: str) -> float:
    return len(text.split()) * TOKENS_PER_WORD


def split_sentences(text: str) -> list[str]:
    """Split on sentence terminators followed by a capital/digit, blank lines and list/heading lines."""
    out: list[str] = []
    for part in _SENT_RE.split(text):
        s = " ".join(part.split())
        if s:
            out.append(s)
    return out


def dedupe(sentences: Sequence[str]) -> list[str]:
    """Drop exact repeats (chunk overlap repeats sentences), keeping first occurrence order."""
    seen: set[str] = set()
    out = []
    for s in sentences:
        if s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _truncate(sentence: str, budget: int) -> str:
    words = sentence.split()
    n = max(1, int(budget / TOKENS_PER_WORD))
    return sentence if len(words) <= n else " ".join(words[:n]) + "…"


def join_selected(sentences: Sequence[str], picked: Sequence[int]) -> str:
    """Join chosen sentence indexes in document order; ' … ' between non-adjacent spans."""
    idx = sorted(set(picked))
    parts: list[str] = []
    prev = None
    for i in idx:
        if prev is not None:
            parts.append(" " if i == prev + 1 else ELLIPSIS)
        parts.append(sentences[i])
        prev = i
    return "".join(parts)


def select_first(sentences: Sequence[str], budget: int) -> str:
    """fast mode: leading sentences up to the token budget."""
    picked: list[int] = []
    used = 0.0
    for i, s in enumerate(sentences):
        t = est_tokens(s)
        if used + t > budget:
            break
        picked.append(i)
        used += t
    if not picked and sentences:
        return _truncate(sentences[0], budget)
    return join_selected(sentences, picked)


def select_top(sentences: Sequence[str], scores: Sequence[float], budget: int) -> str:
    """balanced/deep: best-scoring sentences up to the budget, emitted in document order."""
    order = sorted(range(len(sentences)), key=lambda i: (-scores[i], i))
    picked: list[int] = []
    used = 0.0
    for i in order:
        t = est_tokens(sentences[i])
        if used + t > budget:
            continue
        picked.append(i)
        used += t
    if not picked and order:
        return _truncate(sentences[order[0]], budget)
    return join_selected(sentences, picked)


def rrf(rankings: Sequence[Sequence[str]], k: int = 60) -> list[tuple[str, float]]:
    """Reciprocal rank fusion over ranked id lists; returns (id, score) best first (ties by first appearance)."""
    scores: dict[str, float] = {}
    for ranking in rankings:
        for rank, key in enumerate(ranking, start=1):
            scores[key] = scores.get(key, 0.0) + 1.0 / (k + rank)
    return sorted(scores.items(), key=lambda kv: -kv[1])


def cap_per_doc(ranked: Sequence[tuple[str, str]], limit: int = 3) -> list[str]:
    """ranked: (chunk_id, doc_id) best first; keep at most `limit` chunks per doc."""
    counts: dict[str, int] = {}
    out = []
    for chunk_id, doc_id in ranked:
        if counts.get(doc_id, 0) < limit:
            counts[doc_id] = counts.get(doc_id, 0) + 1
            out.append(chunk_id)
    return out


_WORD = re.compile(r"[a-z0-9]+")
_STOP = frozenset("a an and are as at be by for from has have in is it its of on or that the this to was were "
                  "what when where which who why will with how does did do".split())


def _terms(text: str) -> set[str]:
    return {w for w in _WORD.findall(text.lower()) if w not in _STOP and len(w) > 1}


def lexical_prefilter(sentences: Sequence[str], query: str, keep: int) -> list[int]:
    """Indices of up to `keep` sentences worth sending to the cross-encoder, in document order.

    Score = query-term overlap (cheap, no model). The first sentence is always kept as context; ties keep
    earlier sentences. This bounds cross-encoder cost without dropping the relevant sentence when it sits
    deep inside a long chunk."""
    if len(sentences) <= keep:
        return list(range(len(sentences)))
    q = _terms(query)
    scored = sorted(range(len(sentences)), key=lambda i: (-len(q & _terms(sentences[i])), i))
    picked = set(scored[: max(keep - 1, 1)]) | {0}
    return sorted(picked)[:keep] if len(picked) > keep else sorted(picked)


def lexical_scores(sentences: Sequence[str], query: str) -> list[float]:
    """Query-term overlap per sentence scaled into [0, 1): the ranking used when the cross-encoder ran out of
    time (higher is better; earlier sentences win ties through select_top's index tie-break)."""
    q = _terms(query)
    raw = [len(q & _terms(s)) for s in sentences]
    top = max(raw, default=0)
    return [r / (top + 1) for r in raw]
