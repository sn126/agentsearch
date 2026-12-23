"""Chat fast path (search-first): route a question, build the quick answer's context.

Every chat turn starts with an instant search on the user's own words (no LLM call), run by the API as the asking
user through the public `retrieval.search` (so the authoritative ACL check and the acl_set visibility filter apply),
and its results are shown at once as sources S1..Sn. Then the turn takes one of two paths:

- `quick`: one streamed answer from a fast model (`quick` stage, llm/routing.py) that reads only the top passages
  of those sources and cites them with the usual [Sn] markers;
- `research`: the existing agent loop (plan, search, read, list), seeded with the instant results.

`classify` decides with cheap rules, no LLM call: anything that needs every matching document (lists, counts, totals,
superlatives over a set, comparisons), joins across documents, or the conversation's context goes to the research
loop, because one search's top passages cannot answer it completely. An LLM classifier was not added: the rules
route all 40 company-eval questions correctly (tests/agent/test_fastpath.py) at zero latency and cost.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

QUICK_SOURCES = 8  # instant search results (the tool's max_results)
CONTEXT_DOCS = 4  # the top sources whose stored text is read for the quick answer's passages
PASSAGE_TOKENS = 450  # per top document, lexically selected sentences in document order
SEED_EXCERPT_CHARS = 160  # per source in the research loop's seed message
CONTINUE_PREFIX = "Continue: read the documents you could not read before"

_W = r"[^\W_]+"
_PLURAL_SET = (r"customers|clients|vendors|suppliers|partners|invoices|bills|contracts|agreements|ndas|msas|sows|"
               r"pilots|orders|pos|purchase orders|payments|employees|people|staff|hires|candidates|documents|docs|"
               r"files|policies|reports|projects|deals|opportunities|accounts|tickets|incidents|meetings|assessments|"
               r"companies|teams|products|licen[cs]es|renewals|disputes|lawsuits|claims|expenses|transactions|"
               r"signers|signatories|names|entries|records|items")
_TIME_UNITS = r"(?:seconds?|minutes?|hours?|days?|weeks?|months?|years?|business days|working days|times?)"

# (reason, pattern) in priority order; the first that matches routes the question to the research loop
_RESEARCH_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("enumeration", re.compile(r"^\s*(?:please\s+)?(?:list|enumerate|name all|show (?:me )?all|give me (?:a )?list)\b",
                               re.IGNORECASE)),
    ("enumeration", re.compile(r"\b(?:list|enumerate)\s+(?:all|every|each|the)\b", re.IGNORECASE)),
    # "how many invoices are overdue" counts a set; "how many seats does the office hold" asks one document's fact
    ("count", re.compile(rf"\bhow many\b(?!\s+(?:{_W}\s+)?{_TIME_UNITS}\b)"
                         rf"(?!(?:\s+{_W}){{1,3}}\s+(?:does|did|will|can|could|must|should|would|is)\s+(?!we\b|you\b|i\b))",
                         re.IGNORECASE)),
    ("count", re.compile(r"\b(?:number|count) of\b", re.IGNORECASE)),
    ("aggregation", re.compile(r"\b(?:in total|total (?:amount|value|spend|spent|cost|revenue|invoiced|paid|owed|"
                               r"outstanding|overdue|number)|sum of|summing|sum up|add(?:ing)? up|altogether|combined|on average|average|"
                               r"all (?:two|three|four|five|six|seven|eight|nine|ten|twelve|\d+))\b", re.IGNORECASE)),
    ("aggregation", re.compile(r"\bhow much\b.*\b(?:paid|invoiced|billed|spent|owe[sd]?|earned|received)\b.*"
                               r"\b(?:total|all|so far|to date|overall|ever)\b", re.IGNORECASE)),
    ("enumeration", re.compile(rf"(?:\b(?:which|what|list|all|every|each|any)|^\s*for)\s+(?:{_W}\s+){{0,2}}"
                               rf"(?:{_PLURAL_SET})\b", re.IGNORECASE)),
    ("enumeration", re.compile(r"\b(?:all|every|each)\s+(?:of\s+)?(?:the\s+|our\s+)?" + _W + r"s\b", re.IGNORECASE)),
    ("superlative", re.compile(r"\b(?:largest|biggest|smallest|highest|lowest|most|least|fewest|latest|earliest|"
                               r"oldest|newest|first|last)\b(?=.*\b(?:which|who|what)\b)|"
                               r"\b(?:which|who|what)\b.*\b(?:largest|biggest|smallest|highest|lowest|the most|the least|"
                               r"fewest)\b", re.IGNORECASE)),
    ("comparison", re.compile(r"\b(?:compare|comparison|versus|vs\.?|difference between|differ from|trend|over time|"
                              r"timeline|history of|changed? (?:since|between)|across|(?:longer|shorter|larger|bigger|"
                              r"smaller|higher|lower|older|newer|earlier|later|faster|slower|cheaper)\s+than)\b|"
                              r"\bhow (?:many|much)\b[^?]*\b(?:longer|shorter|more|less|fewer|larger|bigger|smaller|"
                              r"higher|lower)\b[^?]*\bthan\b|"
                              r"\b(?:grow|grew|grown|increase[sd]?|decrease[sd]?|change[sd]?|rise|rose|fall|fell|"
                              r"drop(?:ped)?)\b[^?]*\bfrom\b[^?]*\bto\b", re.IGNORECASE)),
    ("multihop", re.compile(r"\b(?:is|are|was|were)\s+also\b|\balso\s+(?:in|has|have|had|signed|rated)\b|"
                            r"\b(?:that|who|whose|which)\b[^?]*\b(?:later|never|currently|still|also)\b|"
                            r"\bthe same (?:month|year|quarter|week|day|time)\b|"
                            r"\b(?:owned|led|run|managed|signed|created|approved)\s+by\s+the\b[^?]*\b"
                            r"(?:owned|led|run|managed|signed|created|approved)\s+by\b", re.IGNORECASE)),
    # two different identifiers (INC-2291 and INC-2347, PO-1 and PO-2): a question across documents
    ("multihop", re.compile(r"\b([A-Z]{2,}-\d[\w-]*)\b.*\b(?!\1\b)[A-Z]{2,}-\d[\w-]*\b")),
]
_FOLLOW_UP = re.compile(r"^\s*(?:and|but|also|so|then|what about|how about|why|what else|more|continue|go on|"
                        r"it|its|it's|that|those|these|this|they|them|their|he|she|his|her)\b", re.IGNORECASE)
_ANAPHORA = re.compile(r"\b(?:it|its|that one|those|these|they|them|their|the same|the other|above|previous|"
                       r"earlier|you said|you mentioned)\b", re.IGNORECASE)


@dataclass(frozen=True)
class Route:
    path: str  # "quick" | "research"
    reason: str


def classify(message: str, has_history: bool = False, mode: str = "auto") -> Route:
    """Pick the path for one chat turn. `mode` is the caller's choice: quick | research force a path (the web's
    "Research deeper" asks for research); auto applies the rules."""
    if mode == "research":
        return Route("research", "requested")
    if mode == "quick":
        return Route("quick", "requested")
    text = " ".join((message or "").split())
    if text.startswith(CONTINUE_PREFIX):
        return Route("research", "continue")
    if has_history and (_FOLLOW_UP.match(text) or _ANAPHORA.search(text) or len(text.split()) <= 4):
        return Route("research", "follow_up")  # one search on the bare words would miss the conversation's context
    for reason, rx in _RESEARCH_RULES:
        if rx.search(text):
            return Route("research", reason)
    if len(text) > 400:
        return Route("research", "long")
    return Route("quick", "lookup")


# ---------------------------------------------------------------- instant search (API side)

INSTANT_MODE = "fast"  # retrieval + ACL check, no cross-encoder: tens of ms (balanced reranks on CPU, seconds)
SOURCE_KEYS = ("sid", "doc_id", "doc_version", "chunk_ids", "title", "uri", "excerpt")


@dataclass
class Instant:
    sources: list[dict[str, Any]]  # S1..Sn, the SourceBook form the agent tools use
    timings_ms: dict[str, float]
    stats: dict[str, Any]
    index_generation: str | None
    duration_ms: float
    error: str | None = None


async def instant_search(p: Any, message: str, connector_ids: list[str] | None, max_sources: int,
                         search: Any = None) -> Instant:
    """One search on the user's own words, as principal `p`, through the public retrieval.search (its authoritative
    ACL check is the only path to results). Never raises: on failure the turn goes to the research loop."""
    import logging
    import time

    from agentsearch.agent.tools import SourceBook
    from agentsearch.types import SearchRequest

    if search is None:
        from agentsearch.retrieval import search
    t0 = time.perf_counter()
    req = SearchRequest(objective=" ".join(message.split())[:1000], queries=[], mode=INSTANT_MODE,
                        max_results=QUICK_SOURCES, connector_ids=connector_ids)
    try:
        resp = await search(p, req)
    except Exception as e:
        logging.getLogger(__name__).warning("instant search failed: %s", e)
        return Instant([], {}, {}, None, round((time.perf_counter() - t0) * 1000, 1), error=type(e).__name__)
    book = SourceBook([], max_sources)
    for r in resp.results:
        book.add(r.doc_id, r.doc_version, r.chunk_ids, r.title, r.uri, r.excerpt)
    return Instant(book.sources, dict(resp.timings_ms or {}), dict(resp.stats or {}), resp.index_generation,
                   round((time.perf_counter() - t0) * 1000, 1))


# ---------------------------------------------------------------- quick answer context

def passages(text: str, question: str, budget: int = PASSAGE_TOKENS) -> str:
    """The sentences of a document most related to the question (lexical score, no reranker: the CPU cross-encoder
    costs seconds), in document order, within `budget` tokens."""
    from agentsearch.retrieval import excerpts as ex

    sents = ex.dedupe(ex.split_sentences(text or ""))
    if not sents:
        return ""
    if sum(ex.est_tokens(s) for s in sents) <= budget:
        return " ".join(sents)
    return ex.select_top(sents, ex.lexical_scores(sents, question), budget)


def context_sources(sources: list[dict[str, Any]], texts: dict[str, str], question: str) -> list[dict[str, Any]]:
    """Sources as the quick model sees them: the top CONTEXT_DOCS with passages chosen from their stored text (when
    readable now), the rest with their search excerpt. Pure."""
    out = []
    for i, s in enumerate(sources):
        body = s.get("excerpt") or ""
        if i < CONTEXT_DOCS and texts.get(s["doc_id"]):
            body = passages(texts[s["doc_id"]], question) or body
        out.append({**s, "excerpt": body})
    return out


def seed_message(question: str, sources: list[dict[str, Any]]) -> str:
    """The research loop's first user message when the instant search already found sources: the question plus those
    results, so the model starts from them (and cites them as [Sn]) instead of repeating the same search."""
    if not sources:
        return question
    from agentsearch.agent.tools import format_tool_result

    # short excerpts: this message is re-sent on every step of the loop, and lite's per-run cost limit is tight
    short = [{**s, "excerpt": clip(s.get("excerpt") or "", SEED_EXCERPT_CHARS)} for s in sources]
    return (f"{question}\n\n<initial_search_results>\nAn initial search for this question returned the sources "
            f"below (cite them as [Sn]). They may be incomplete: search, list and extract for more as needed.\n\n"
            f"{format_tool_result(short)}\n</initial_search_results>")


def clip(text: str, n: int) -> str:
    text = " ".join(text.split())
    if len(text) <= n:
        return text
    return text[:n].rsplit(" ", 1)[0] + " …"
