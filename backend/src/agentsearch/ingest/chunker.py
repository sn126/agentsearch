"""Chunker: ~400-token windows, 60-token overlap, paragraph/sentence boundaries.
Tokens are approximated as words * 1.3."""
import re

TOKENS_PER_WORD = 1.3
WINDOW_TOKENS = 400
OVERLAP_TOKENS = 60

_SENT = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(\[])")


def approx_tokens(text: str) -> int:
    return round(len(text.split()) * TOKENS_PER_WORD)


def _units(text: str, max_words: int) -> list[tuple[str, bool]]:
    """(text, starts_paragraph) units: sentences, with over-long sentences cut into word runs."""
    out: list[tuple[str, bool]] = []
    for para in re.split(r"\n\s*\n", text):
        first = True
        for sent in _SENT.split(para.strip()):
            words = sent.split()
            for i in range(0, len(words), max_words):
                out.append((" ".join(words[i : i + max_words]), first))
                first = False
    return out


def _join(units: list[tuple[str, bool]]) -> str:
    s = ""
    for i, (t, new_para) in enumerate(units):
        s += t if i == 0 else (("\n\n" if new_para else " ") + t)
    return s


def chunk_text(text: str, window_tokens: int = WINDOW_TOKENS, overlap_tokens: int = OVERLAP_TOKENS) -> list[str]:
    max_words = max(1, int(window_tokens / TOKENS_PER_WORD))
    overlap_words = int(overlap_tokens / TOKENS_PER_WORD)
    chunks: list[str] = []
    cur: list[tuple[str, bool]] = []
    cur_words = 0
    new_units = 0  # units in `cur` that no emitted chunk contains yet
    for unit in _units(text, max_words):
        w = len(unit[0].split())
        if cur and cur_words + w > max_words:
            chunks.append(_join(cur))
            tail: list[tuple[str, bool]] = []
            tw = 0
            for prev in reversed(cur):
                pw = len(prev[0].split())
                if tw + pw > overlap_words:
                    break
                tail.insert(0, prev)
                tw += pw
            cur, cur_words, new_units = tail, tw, 0
        cur.append(unit)
        cur_words += w
        new_units += 1
    if cur and new_units:
        chunks.append(_join(cur))
    return chunks
