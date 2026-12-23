"""Final-answer checks that decide one retry of the final answer step (pure functions, safe in workflow code).

The structured final call sometimes returns an empty or all-zero result, or a count of 0 beside a non-empty item
list, although the research notes cite sources (company eval b06, c06). The workflows retry that step once when
these checks fire; the retry is an ordinary metered LLM call."""
import re
from typing import Any

_SID = re.compile(r"\[(S\d+)\]")
_COUNT_KEY = re.compile(r"count|^(n|num|number|total)(_|$)|_(n|num|number)$", re.IGNORECASE)

EMPTY, COUNT_ZERO = "empty", "count_zero"


def cited(text: str) -> set[str]:
    return set(_SID.findall(text or ""))


def _zero(v: Any) -> bool:
    if isinstance(v, dict):
        return all(_zero(x) for x in v.values())
    if isinstance(v, list):
        return all(_zero(x) for x in v)
    # a flag (`found: true`) is no content: {count: 0, found: true, items: []} is still an empty answer (c11)
    return v is None or isinstance(v, bool) or v == 0 or (isinstance(v, str) and not v.strip())


def _has_items(v: Any) -> bool:
    if isinstance(v, list):
        return bool(v)
    if isinstance(v, dict):
        return any(_has_items(x) for x in v.values())
    return False


def _count_zero_beside_items(v: Any) -> bool:
    if isinstance(v, list):
        return any(_count_zero_beside_items(x) for x in v)
    if not isinstance(v, dict):
        return False
    zero = any(_COUNT_KEY.search(k) and isinstance(x, int) and not isinstance(x, bool) and x == 0
               for k, x in v.items())
    if zero and any(_has_items(x) for k, x in v.items() if not _COUNT_KEY.search(k)):
        return True
    return any(_count_zero_beside_items(x) for x in v.values())


def _evidence(notes: list[str], sources: list[dict[str, Any]]) -> bool:
    """The run found something: its notes cite an active source, or a query it ran returned records."""
    from agentsearch.facts.consistency import collect
    active = {s["sid"] for s in sources if not s.get("dropped")}
    if any(cited(n) & active for n in notes):
        return True
    return any(lg.get("count") for lg in collect([s for s in sources if not s.get("dropped")]))


def research_retry_reason(output: Any, notes: list[str], sources: list[dict[str, Any]]) -> str | None:
    """Why the structured final output deserves one retry, or None."""
    if not _evidence(notes, sources):
        return None
    if _zero(output):
        return EMPTY
    if _count_zero_beside_items(output):
        return COUNT_ZERO
    return None


def chat_retry_reason(answer: str | None, notes: list[str], sources: list[dict[str, Any]]) -> str | None:
    """Why a chat answer deserves one retry of the final answer step, or None: it is empty, or it states a count
    of 0 while citing records of a query that returned some."""
    from agentsearch.facts.consistency import collect, stated_numbers
    if not _evidence(notes, sources):
        return None
    text = (answer or "").strip()
    if not text:
        return EMPTY
    cites = cited(text)
    nums = stated_numbers(text)
    for lg in collect(sources):
        n = lg.get("count") or 0
        if n and 0 in nums and n not in nums and any(set(r) & cites for r in lg.get("record_sids") or []):
            return COUNT_ZERO
    return None
