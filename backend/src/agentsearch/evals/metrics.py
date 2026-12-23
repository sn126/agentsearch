"""Pure metric functions for the eval harness (no I/O)."""
from __future__ import annotations

import math
import re
import unicodedata
from collections import defaultdict
from collections.abc import Iterable, Sequence

# Nominal probability attached to each stated confidence level (used for ECE).
CONFIDENCE_PROB = {"high": 0.9, "medium": 0.6, "low": 0.3}


def dedupe_keep_order(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out = []
    for x in items:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


def recall_at_k(ranked: Sequence[str], gold: Iterable[str], k: int) -> float:
    """Fraction of gold docs found in the first k distinct ranked docs. Empty gold -> 1.0."""
    gold = set(gold)
    if not gold:
        return 1.0
    top = set(dedupe_keep_order(ranked)[:k])
    return len(gold & top) / len(gold)


def reciprocal_rank(ranked: Sequence[str], gold: Iterable[str]) -> float:
    """1/rank of the first gold doc among distinct ranked docs; 0 if none."""
    gold = set(gold)
    for i, d in enumerate(dedupe_keep_order(ranked), start=1):
        if d in gold:
            return 1.0 / i
    return 0.0


def ndcg_at_k(ranked: Sequence[str], gold: Iterable[str], k: int) -> float:
    """nDCG@k with binary relevance over distinct ranked docs: DCG / ideal DCG (min(|gold|, k) hits on top).
    Empty gold -> 1.0."""
    gold = set(gold)
    if not gold:
        return 1.0
    dcg = sum(1.0 / math.log2(i + 1) for i, d in enumerate(dedupe_keep_order(ranked)[:k], start=1) if d in gold)
    ideal = sum(1.0 / math.log2(i + 1) for i in range(1, min(len(gold), k) + 1))
    return dcg / ideal


def mean(xs: Sequence[float]) -> float:
    return sum(xs) / len(xs) if xs else 0.0


def mrr(rrs: Sequence[float]) -> float:
    return mean(rrs)


def percentile(xs: Sequence[float], p: float) -> float:
    """Linear-interpolated percentile, p in [0, 100]. Empty -> 0.0."""
    if not xs:
        return 0.0
    s = sorted(xs)
    if len(s) == 1:
        return float(s[0])
    pos = (len(s) - 1) * p / 100.0
    lo, hi = math.floor(pos), math.ceil(pos)
    return float(s[lo] + (s[hi] - s[lo]) * (pos - lo))


_NUM_COMMA = re.compile(r"(?<=\d),(?=\d{3}\b)")


def normalize(text: str) -> str:
    """Lowercase, strip accents/currency/thousand separators/punctuation, collapse whitespace."""
    t = unicodedata.normalize("NFKD", text or "")
    t = "".join(c for c in t if not unicodedata.combining(c)).lower()
    t = _NUM_COMMA.sub("", t)
    t = t.replace("%", " percent").replace("$", " ")
    t = re.sub(r"[^\w.:\-\s]", " ", t)
    t = re.sub(r"(?<!\d)\.|\.(?!\d)", " ", t)  # keep decimal points only
    t = re.sub(r"\s+", " ", t).strip()
    return t


def contains(haystack: str, needle: str) -> bool:
    """Normalized, word-bounded containment of needle in haystack."""
    n = normalize(needle)
    if not n:
        return False
    return re.search(rf"(?<![\w.]){re.escape(n)}(?![\w]|\.\d)", normalize(haystack)) is not None


def contains_any(haystack: str, needles: Iterable[str]) -> bool:
    return any(contains(haystack, n) for n in needles)


def answer_correct(kind: str, found: bool, answer_text: str, golds: Sequence[str],
                   all_of: Sequence[str] = (), none_of: Sequence[str] = ()) -> bool:
    """Containment-based correctness.

    Answerable kinds: the answer text contains the canonical answer or an alias.
    Unanswerable kinds: the system declined (found false or empty answer) and, for
    ACL-protected answers, did not reveal any gold string anywhere in the answer text.
    Enumeration: the answer names every item of `all_of` (the complete list), names nothing in `none_of` (items
    the asker may not read), and contains the canonical answer (e.g. the count) when there is one.
    """
    if kind == "enumeration":
        complete = all(contains(answer_text, n) for n in all_of)
        leaked = contains_any(answer_text, none_of)
        return complete and not leaked and (contains_any(answer_text, golds) if golds else True)
    if kind in ("unanswerable_acl", "unanswerable_absent"):
        revealed = contains_any(answer_text, golds) if golds else False
        declined = (not found) or not normalize(answer_text)
        return declined and not revealed
    return contains_any(answer_text, golds)


def ece(samples: Sequence[tuple[float, bool]], n_bins: int = 10) -> float:
    """Expected calibration error over (confidence_prob, correct) samples with equal-width bins."""
    if not samples:
        return 0.0
    bins: dict[int, list[tuple[float, bool]]] = defaultdict(list)
    for conf, ok in samples:
        bins[min(int(conf * n_bins), n_bins - 1)].append((conf, ok))
    total = len(samples)
    err = 0.0
    for b in bins.values():
        conf = mean([c for c, _ in b])
        acc = mean([1.0 if ok else 0.0 for _, ok in b])
        err += len(b) / total * abs(acc - conf)
    return err


def reliability_by_label(samples: Sequence[tuple[str, bool]]) -> dict[str, dict]:
    """Accuracy per confidence label: {label: {n, accuracy, nominal}}."""
    out: dict[str, dict] = {}
    for label in ("high", "medium", "low"):
        xs = [ok for lab, ok in samples if lab == label]
        if xs:
            out[label] = {"n": len(xs), "accuracy": mean([1.0 if x else 0.0 for x in xs]),
                          "nominal": CONFIDENCE_PROB[label]}
    return out


def ece_from_labels(samples: Sequence[tuple[str, bool]]) -> float:
    """ECE where each label is its own bin at the nominal probability."""
    pts = [(CONFIDENCE_PROB[lab], ok) for lab, ok in samples if lab in CONFIDENCE_PROB]
    if not pts:
        return 1.0
    total = len(pts)
    err = 0.0
    for lab in CONFIDENCE_PROB:
        b = [ok for p, ok in pts if p == CONFIDENCE_PROB[lab]]
        if b:
            err += len(b) / total * abs(mean([1.0 if x else 0.0 for x in b]) - CONFIDENCE_PROB[lab])
    return err


def citation_precision(cited: Iterable[str], gold: Iterable[str]) -> float | None:
    """|cited ∩ gold| / |cited|; None when nothing was cited."""
    c = set(cited)
    if not c:
        return None
    return len(c & set(gold)) / len(c)
