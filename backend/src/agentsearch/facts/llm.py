"""LLM calls of the fact layer: one schema-constrained call per document on the `extract` stage (llm/routing.py).

Constrained decoding is the gateway's job: `output_config.format` json_schema becomes Claude structured outputs, or
`response_format` json_schema (strict / grammar) on openai_compat endpoints, or JSON mode plus the schema in the
prompt for models without either (llm/openai_compat.py). Here: parse, validate against the schema, and on failure
one repair turn; then give up (the document is marked failed and retried by the task, never filled best-effort).

Two callers share the request and parsing code:
  GatewayLLM   the ingest path: a budget reservation per document (tenant budget, tier `AS_FACTS_TIER`), the
               gateway meters every token into llm_usage
  ProviderLLM  in-process provider (evals; no database): FakeProvider, Anthropic or an openai_compat endpoint
"""
from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass, field
from typing import Any, Protocol, Self

log = logging.getLogger("agentsearch.facts.llm")
PROMPT_VERSION = 1
SYSTEM_ID = "00000000-0000-0000-0000-000000000000"  # reservation user for ingest work (no per-user cap)
NS = uuid.UUID("6f1d3c55-1e2a-4c55-9a1e-5ad0c0f00d15")

EXTRACT_SYSTEM = """You extract facts from one business document into JSON that matches the schema.

Rules:
- Use only what the document states. If the document does not state a value, use null (for a field: \
{{"value": null, "quote": ""}}). Never guess, infer or compute a value.
- `quote` is copied character for character from the document: the shortest span (usually one line or one \
sentence) that contains the value. Do not paraphrase, reorder or fix typos in a quote.
- Dates as YYYY-MM-DD. Amounts as a number without thousands separators, plus the ISO 4217 currency code \
($ = USD unless the document says otherwise). Durations: term_months is the term in months (2 years = 24).
- Enum fields take one of the listed values, chosen from the document's own words.
- Names exactly as written in the document (keep legal suffixes like Inc. or Ltd.).
{org}"""

CLASSIFY_SYSTEM = """Classify one business document into exactly one type.

Types:
{types}

Answer with the type and your confidence. Choose `other` when none fits well."""

USER = "Document type: {doc_type}\nTitle: {title}\n\n<document>\n{text}\n</document>"
MAX_DOC_CHARS = 24_000
WINDOW_CHARS = 9_000


def org_line(self_names: list[str] | None) -> str:
    if not self_names:
        return ""
    return (f"- Our organisation (the workspace owner) is {self_names[0]}"
            + (f", also written {', '.join(self_names[1:3])}" if len(self_names) > 1 else "") + ".")


def window(text: str, max_chars: int = WINDOW_CHARS) -> str:
    """Field-targeted window for long documents: the head (title, parties, dates), lines carrying field labels
    (payment terms, amounts, status, term, fee, rating), and the tail (signature block). Short documents whole."""
    if len(text) <= max_chars:
        return text
    import re
    head, tail = text[: max_chars // 3], text[-max_chars // 4:]
    budget = max_chars - len(head) - len(tail)
    picked: list[str] = []
    pat = re.compile(r"\b(?:payment|terms?|amount|total|fee|due|status|effective|signed|between|party|parties|"
                     r"customer|supplier|vendor|rating|risk|invoice|order|version|supersed)\w*", re.IGNORECASE)
    for line in text[len(head): len(text) - len(tail)].split("\n"):
        if pat.search(line) and budget - len(line) > 0:
            picked.append(line)
            budget -= len(line) + 1
    return head + "\n[...]\n" + "\n".join(picked) + "\n[...]\n" + tail


@dataclass
class Usage:
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    model: str | None = None
    errors: list[str] = field(default_factory=list)

    def add(self, msg: dict[str, Any], model: str | None) -> None:
        from agentsearch.llm.pricing import cost_usd

        u = msg.get("usage") or {}
        self.calls += 1
        self.input_tokens += int(u.get("input_tokens") or 0)
        self.output_tokens += int(u.get("output_tokens") or 0)
        self.model = msg.get("model") or model
        try:
            self.cost_usd += float(cost_usd(self.model, u, model))
        except Exception:
            pass


class LLM(Protocol):
    model: str
    usage: Usage

    async def structured(self, system: str, user: str, schema: dict[str, Any], max_tokens: int) -> dict | None:
        ...


def _body(model: str, system: str, messages: list[dict], schema: dict, max_tokens: int) -> dict[str, Any]:
    return {"model": model, "max_tokens": max_tokens, "system": system, "messages": messages,
            "thinking": {"type": "disabled"}, "temperature": 0,
            "output_config": {"format": {"type": "json_schema", "schema": schema}, "effort": "low"}}


def _text(msg: dict) -> str:
    return "".join(b.get("text", "") for b in msg.get("content") or [] if b.get("type") == "text")


def parse(text: str, schema: dict) -> tuple[dict | None, str]:
    import jsonschema

    t = (text or "").strip()
    if t.startswith("```"):
        t = t.strip("`")
        t = t[t.find("{"):] if "{" in t else t
    if "{" in t and not t.startswith("{"):
        t = t[t.find("{"):]
    if "}" in t:
        t = t[: t.rfind("}") + 1]
    try:
        v = json.loads(t)
        jsonschema.validate(v, schema)
        return v, ""
    except Exception as e:
        return None, str(e)[:300]


class _Base:
    model: str
    usage: Usage

    async def _create(self, body: dict) -> dict:
        raise NotImplementedError

    async def structured(self, system: str, user: str, schema: dict[str, Any], max_tokens: int) -> dict | None:
        messages = [{"role": "user", "content": user}]
        for attempt in range(2):
            msg = await self._create(_body(self.model, system, messages, schema, max_tokens))
            self.usage.add(msg, self.model)
            txt = _text(msg)
            if msg.get("stop_reason") in ("refusal",):
                self.usage.errors.append("refusal")
                return None
            v, err = parse(txt, schema)
            if v is not None:
                return v
            self.usage.errors.append(f"invalid_output: {err[:120]}")
            if attempt == 0:  # one repair turn
                messages = [*messages, {"role": "assistant", "content": txt[:8000] or "{}"},
                            {"role": "user", "content": f"That output does not match the schema ({err[:200]}). "
                                                        "Reply with the corrected JSON only."}]
        return None


class ProviderLLM(_Base):
    """In-process provider call (evals, tests): no gateway, no budget ledger; usage is still counted."""

    def __init__(self, model: str, provider=None, tier: str = "lite"):
        from agentsearch.llm.providers import get_provider

        self.model, self.tier = model, tier
        self.provider = provider or get_provider()
        self.usage = Usage()

    async def _create(self, body: dict) -> dict:
        from agentsearch.llm.base import CallContext

        return await self.provider.create(body, CallContext(tier=self.tier))  # adapters apply the model's rules


class GatewayLLM(_Base):
    """The ingest path: through the LLM gateway with one budget reservation per document (settled at the end)."""

    def __init__(self, tenant_id: str, tier: str, key: str):
        from agentsearch.llm.routing import routing

        r = routing()
        c = r.choose("extract", tier)
        self.model, self.tier, self.tenant_id = c.model, tier, str(tenant_id)
        self.max_tokens = c.max_tokens
        self.run_id = str(uuid.uuid5(NS, key))  # one pseudo-run per extraction task attempt (llm_usage.run_id)
        self.usage = Usage()
        self._res = None
        self._client = None

    async def __aenter__(self) -> Self:
        from agentsearch.llm import client

        self._res = await client.reserve(self.run_id, self.tenant_id, SYSTEM_ID, self.tier)
        self._client = client.anthropic_client(self._res.id)
        return self

    async def __aexit__(self, *exc) -> None:
        from agentsearch.llm import client

        if self._res is not None:
            try:
                await client.settle(self._res.id, "failure" if exc[0] else "success")
            except Exception:
                log.warning("could not settle extraction reservation %s", self._res.id)

    async def _create(self, body: dict) -> dict:
        assert self._client is not None, "use `async with GatewayLLM(...)`"
        b = dict(body)
        betas = b.pop("betas", None)
        kw = {"betas": betas} if betas else {}
        msg = await self._client.beta.messages.create(**b, **kw)
        return msg.model_dump(mode="json", exclude_none=True)


def classify_prompt() -> str:
    from agentsearch.facts.schemas import DOC_TYPES, TYPE_HELP

    return CLASSIFY_SYSTEM.format(types="\n".join(f"- {t}: {TYPE_HELP[t]}" for t in DOC_TYPES))
