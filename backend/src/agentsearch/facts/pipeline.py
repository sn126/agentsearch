"""Per document version: classify -> extract (per type) -> verify -> merge. Pure apart from the injected LLM and
GLiNER callers, so the eval runs it without a database (evals/facts.py) and the task runs it with the gateway.

Tiers (llm/capabilities.py): T0 = no LLM (rules, plus GLiNER when installed); T1/T2/T3 = rules plus one
schema-constrained call per document on the `extract` stage (and one classify call for documents the rules cannot
place). Every value records its `extractor`; where rules and the model agree confidence is high, a disagreement is
kept and flagged (`disputed`), and unverified values are stored but never used for exact answers.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from agentsearch.facts import normalize as N
from agentsearch.facts import rules, verify
from agentsearch.facts.llm import EXTRACT_SYSTEM, LLM, MAX_DOC_CHARS, USER, classify_prompt, org_line, window
from agentsearch.facts.schemas import CLASSIFY_SCHEMA, SCHEMAS, FieldValue, extracted_types, json_schema

log = logging.getLogger("agentsearch.facts.pipeline")
EXTRACT_MAX_TOKENS = 4000


@dataclass
class DocInput:
    doc_id: str
    version: int
    title: str
    text: str
    path: str = ""


@dataclass
class DocResult:
    doc_type: str
    type_confidence: str
    classifier: str
    status: str  # ok | skipped (type without facts) | unclassified | failed
    extractor: str  # rules | rules+gliner | llm:<model>@p<n>+rules
    facts: list[FieldValue] = field(default_factory=list)
    error: str | None = None
    stats: dict[str, Any] = field(default_factory=dict)


def llm_label(model: str) -> str:
    from agentsearch.facts.llm import PROMPT_VERSION
    return f"llm:{model}@p{PROMPT_VERSION}"


async def process(doc: DocInput, *, llm: LLM | None = None, gliner=None, self_names: list[str] | None = None,
                  policy: list[str] | None = None) -> DocResult:
    text = (doc.text or "")[:MAX_DOC_CHARS * 4]
    c = rules.classify(doc.title, text, doc.path)
    doc_type, conf, classifier = c.doc_type, c.confidence, c.classifier
    if conf == "low" and llm is not None:
        r = await llm.structured(classify_prompt(), USER.format(doc_type="(unknown)", title=doc.title,
                                                                 text=window(text, 4000)), CLASSIFY_SCHEMA, 200)
        if r and r.get("confidence") in ("high", "medium"):
            doc_type, conf, classifier = r["doc_type"], r["confidence"], llm_label(llm.model)
    extractor = "rules" + ("+gliner" if gliner is not None else "")
    if llm is not None:
        extractor = f"{llm_label(llm.model)}+{extractor}"
    if conf == "low":
        return DocResult("other", "low", classifier, "unclassified", extractor)
    if doc_type not in extracted_types(policy):
        return DocResult(doc_type, conf, classifier, "skipped", extractor)

    located = N.Located(text)
    rule_vals = [_verify(fv, doc_type, located) for fv in rules.extract(doc_type, doc.title, text)]
    if gliner is not None and SCHEMAS[doc_type].parties:
        rule_vals += [_verify(fv, doc_type, located) for fv in await gliner.parties(text, rule_vals, self_names)]
    llm_vals: list[FieldValue] = []
    stats: dict[str, Any] = {}
    if llm is not None:
        try:
            out = await llm.structured(EXTRACT_SYSTEM.format(org=org_line(self_names)),
                                       USER.format(doc_type=doc_type, title=doc.title, text=window(text)),
                                       json_schema(doc_type), EXTRACT_MAX_TOKENS)
        except Exception as e:
            return DocResult(doc_type, conf, classifier, "failed", extractor, error=f"{type(e).__name__}: {e}"[:300])
        if out is None:
            return DocResult(doc_type, conf, classifier, "failed", extractor, error="invalid model output",
                             facts=[v for v in rule_vals if v.verified])
        llm_vals = [_verify(fv, doc_type, located) for fv in from_model(doc_type, out, extractor=llm_label(llm.model))]
        stats["llm_values"] = len(llm_vals)
        stats["llm_verified"] = sum(v.verified for v in llm_vals)
    facts = derive_status(doc_type, merge(doc_type, rule_vals, llm_vals), located)
    stats["unverified"] = sum(not f.verified for f in facts)
    stats["disputed"] = sum(bool(f.extra.get("disputed")) for f in facts)
    return DocResult(doc_type, conf, classifier, "ok", extractor, facts, stats=stats)


def _verify(fv: FieldValue, doc_type: str, located: N.Located) -> FieldValue:
    if fv.field == "signature":
        return verify.check_signature(fv, located)
    if fv.field == "party":
        return verify.check_party(fv, located)
    return verify.check(fv, doc_type, located)


def from_model(doc_type: str, out: dict[str, Any], extractor: str) -> list[FieldValue]:
    """The model's JSON -> FieldValues (unverified)."""
    s = SCHEMAS[doc_type]
    vals: list[FieldValue] = []
    for f in s.fields:
        cell = out.get(f.name) or {}
        v = cell.get("value") if isinstance(cell, dict) else None
        if v is None or v == "":
            continue
        if f.kind == "money" and isinstance(v, dict):
            v = [v.get("amount"), v.get("currency")]
        if f.kind == "enum":
            v = str(v).lower()
        vals.append(FieldValue(f.name, f.kind, v, str(cell.get("quote") or ""), extractor, confidence=0.7))
    for p in (out.get("parties") or [])[:4] if s.parties else []:
        if isinstance(p, dict) and p.get("name"):
            vals.append(FieldValue("party", "party", N.clean_party(str(p["name"])), str(p.get("quote") or ""),
                                   extractor, qualifier=(p.get("role") or None), confidence=0.7))
    for g in (out.get("signatures") or [])[:4] if s.signatures else []:
        if isinstance(g, dict) and g.get("signer"):
            vals.append(FieldValue("signature", "person", N.collapse(str(g["signer"])), str(g.get("quote") or ""),
                                   extractor, qualifier=N.clean_party(str(g.get("on_behalf_of") or "")) or None,
                                   extra={"date": g.get("date"), "title": g.get("title")}, confidence=0.7))
    return vals


def derive_status(doc_type: str, facts: list[FieldValue], located) -> list[FieldValue]:
    """A contract with no verified status but a verified, dated signature by a named person is `signed`; the quote
    is that signature line, so the value is verified like any other. Draft cues anywhere in the text block it."""
    if doc_type != "contract" or any(f.field == "status" and f.verified for f in facts):
        return facts
    sig = next((f for f in facts if f.field == "signature" and f.verified and (f.extra or {}).get("date")), None)
    if sig is None:
        return facts
    text = (located.text if hasattr(located, "text") else "").casefold()
    if any(c in text for c in ("draft", "not for signature", "____", "unsigned", "not signed")):
        return facts
    fv = FieldValue("status", "enum", "signed", sig.quote, "derived:signature")
    _verify(fv, doc_type, located)
    if not fv.verified:
        return facts
    fv.confidence = 0.9
    return [f for f in facts if f.field != "status"] + [fv]


def merge(doc_type: str, rule_vals: list[FieldValue], llm_vals: list[FieldValue]) -> list[FieldValue]:
    """Scalar fields: one value each. Verified beats unverified; rules and model agreeing -> confidence 0.99 and
    extractor `<llm>+rules`; both verified but different -> the model's value, flagged `disputed` with the rules
    value recorded (surfaced in coverage). Parties and signatures: union by normalised name."""
    out: list[FieldValue] = []
    s = SCHEMAS[doc_type]
    for f in s.fields:
        r = next((v for v in rule_vals if v.field == f.name and v.verified), None)
        cands = [v for v in llm_vals if v.field == f.name]
        m = next((v for v in cands if v.verified), None)
        if m and r:
            if verify.same_value(f.kind, m.value, r.value):
                m.extractor, m.confidence = f"{m.extractor}+rules", 0.99
            else:
                m.extra["disputed"] = True
                m.extra["rules_value"] = r.value
                m.confidence = 0.6
            out.append(m)
        elif m or r:
            out.append(m or r)
        elif cands:
            out.append(cands[0])  # unverified: stored for coverage, never used for exact answers
        else:
            ur = next((v for v in rule_vals if v.field == f.name), None)
            if ur:
                out.append(ur)
    for fname in ("party", "signature"):
        seen: dict[str, FieldValue] = {}
        for v in [*llm_vals, *rule_vals]:
            if v.field != fname:
                continue
            k = (N.name_norm(str(v.value)) if fname == "party" else " ".join(N.person_tokens(str(v.value))))
            if fname == "signature":
                k += "|" + N.name_norm(v.qualifier or "")
            prev = seen.get(k)
            if prev is None or v.verified and not prev.verified:
                seen[k] = v
            elif v.verified and prev.verified and v.extractor != prev.extractor:
                prev.extractor, prev.confidence = f"{prev.extractor}+{v.extractor}", 0.99
                prev.qualifier = prev.qualifier or v.qualifier
                for kk, vv in v.extra.items():
                    prev.extra.setdefault(kk, vv)
                    if prev.extra.get(kk) is None:
                        prev.extra[kk] = vv
        out.extend(seen.values())
    return out
