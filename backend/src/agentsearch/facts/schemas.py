"""Document types and per-type fact schemas.

Small flat schemas, one per document type, 5-10 fields each: no `oneOf`, no recursion, enums for closed
vocabularies, at most one level of arrays of flat objects (parties, signatures). That is where 8-30 B models with
grammar decoding are reliable. Every field the model fills carries a verbatim `quote`; verify.py checks it.

Versioning: each type has a `version`. Bumping it (or PIPELINE_VERSION, for prompt or rule changes that affect
every type) makes the stored cards stale; `agentsearch facts backfill` re-queues them.

Field kinds and their typed values:
  party   organisation name (text; resolved to an entity cluster at query time, resolve.py)
  person  person name
  date    ISO date (YYYY-MM-DD)
  money   amount + ISO 4217 currency
  int     whole number (days, months, version)
  enum    one of `values`
  id      identifier (invoice / PO / ticket number); `key=True` marks the record key (duplicate copies collapse)
  text    short free text (not aggregated)
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

PIPELINE_VERSION = 1  # classify rules, prompts and verification shared by every type

DOC_TYPES = ("invoice", "purchase_order", "contract", "security_assessment", "policy", "ticket", "other")
# What each type is, for the classifier prompt and the tool description.
TYPE_HELP = {
    "invoice": "a bill sent to a customer or received from a supplier (invoice number, amount, status)",
    "purchase_order": "a purchase order issued to a supplier (PO number, total)",
    "contract": "an agreement between organisations: NDA, master services agreement (MSA), pilot agreement, "
                "statement of work (SOW), data processing agreement (DPA), engagement letter, amendment, order form, "
                "including drafts and redlines",
    "security_assessment": "a vendor security or risk assessment with a risk rating",
    "policy": "an internal company policy or code of conduct",
    "ticket": "a support, incident or service-desk ticket",
    "other": "anything else: minutes, memos, notes, reports, plans, HR letters, press releases, notices, guides",
}
PARTY_ROLES = ("customer", "supplier", "client", "controller", "processor", "other")


@dataclass(frozen=True)
class Field:
    name: str
    kind: str  # party | person | date | money | int | enum | id | text
    help: str
    values: tuple[str, ...] = ()  # enum
    key: bool = False  # record key: copies of one record (same id) collapse into one


@dataclass(frozen=True)
class DocSchema:
    doc_type: str
    version: int
    fields: tuple[Field, ...]
    parties: bool = False  # array `parties`: [{name, role}]
    signatures: bool = False  # array `signatures`: [{signer, title, on_behalf_of, date}]
    virtual: tuple[str, ...] = ()  # query-time fields derived from parties / signatures (query.py)

    def field(self, name: str) -> Field | None:
        return next((f for f in self.fields if f.name == name), None)

    @property
    def key_field(self) -> str | None:
        return next((f.name for f in self.fields if f.key), None)

    def queryable(self) -> dict[str, str]:
        """Field name -> kind, including the virtual fields a query may use."""
        out = {f.name: f.kind for f in self.fields}
        if self.parties:
            out.update(party="party", counterparty="party", counterparty_role="enum")
        if self.signatures:
            out.update(signer="person", our_signer="person", signed_date="date")
        return out


SCHEMAS: dict[str, DocSchema] = {s.doc_type: s for s in (
    DocSchema("invoice", 1, (
        Field("invoice_number", "id", "the invoice number", key=True),
        Field("issuer", "party", "the organisation that issued the invoice (From)"),
        Field("customer", "party", "the organisation billed (Bill to)"),
        Field("invoice_date", "date", "the invoice date"),
        Field("due_date", "date", "the due date, only if stated as a date"),
        Field("payment_terms_days", "int", "payment terms in days (Net N)"),
        Field("amount", "money", "the total amount due or invoiced"),
        Field("status", "enum", "payment status as stated", ("draft", "sent", "paid", "overdue", "void")),
        Field("description", "text", "what the invoice is for"),
    )),
    DocSchema("purchase_order", 1, (
        Field("po_number", "id", "the purchase order number", key=True),
        Field("buyer", "party", "the buying organisation"),
        Field("supplier", "party", "the supplier or vendor"),
        Field("po_date", "date", "the purchase order date"),
        Field("total", "money", "the order total"),
        Field("approver", "person", "the person who approved the order"),
        Field("description", "text", "what is ordered"),
    )),
    DocSchema("contract", 2, (
        Field("contract_kind", "enum", "the kind of agreement",
              ("nda", "msa", "pilot", "sow", "dpa", "engagement_letter", "amendment", "order_form", "other")),
        Field("status", "enum", "signed (executed, with a dated signature) or draft (unsigned, redline, draft)",
              ("signed", "draft", "terminated", "expired")),
        Field("effective_date", "date", "the effective or commencement date stated in the body"),
        Field("payment_terms_days", "int", "payment terms in days (Net N)"),
        Field("term_months", "int", "the term of the agreement in months (2 years = 24)"),
        Field("fee", "money", "the fixed fee or pilot fee, if one is stated"),
        Field("renewal_date", "date", "the date the current term ends and the agreement renews or expires"),
        Field("auto_renew", "enum", "yes if the agreement renews automatically unless notice is given, else no",
              ("yes", "no")),
    ), parties=True, signatures=True, virtual=("party", "counterparty", "counterparty_role", "signer", "our_signer", "signed_date")),
    DocSchema("security_assessment", 1, (
        Field("vendor", "party", "the vendor assessed"),
        Field("assessment_date", "date", "the assessment date"),
        Field("risk_rating", "enum", "the overall risk rating", ("low", "medium", "high", "critical")),
        Field("assessor", "person", "who performed the assessment"),
        Field("service", "text", "the service in scope"),
    )),
    DocSchema("policy", 1, (
        Field("policy_name", "text", "the policy's name"),
        Field("version", "int", "the version number, if stated"),
        Field("effective_date", "date", "the effective date"),
        Field("status", "enum", "current, superseded or draft, as stated", ("current", "superseded", "draft")),
        Field("owner", "person", "the policy owner, if named"),
    )),
    DocSchema("ticket", 1, (
        Field("ticket_id", "id", "the ticket number", key=True),
        Field("status", "enum", "the ticket status", ("open", "in_progress", "resolved", "closed")),
        Field("priority", "enum", "the priority or severity", ("low", "medium", "high", "critical")),
        Field("customer", "party", "the customer organisation, if any"),
        Field("reporter", "person", "who opened the ticket"),
        Field("assignee", "person", "who the ticket is assigned to"),
        Field("opened_date", "date", "the date opened"),
        Field("summary", "text", "a short summary"),
    )),
)}


def extracted_types(policy: list[str] | None = None) -> tuple[str, ...]:
    """The doc_types that get facts (the install's extraction policy; default: every type with a schema)."""
    return tuple(t for t in (policy or SCHEMAS) if t in SCHEMAS)


def schema_versions() -> dict[str, int]:
    return {t: s.version for t, s in sorted(SCHEMAS.items())}


def pipeline_key(extractor: str) -> str:
    """Stable key for 'what produced this card': pipeline + schema versions + extractor (tier/model). A card whose
    key differs from the current one is stale (backfill)."""
    vs = ",".join(f"{t}{v}" for t, v in schema_versions().items())
    return f"p{PIPELINE_VERSION}:{vs}:{extractor}"


# ---------------------------------------------------------------- JSON schema for constrained decoding

def _nullable(t: dict[str, Any]) -> dict[str, Any]:
    """Nullable. An enum is anyOf(enum string, null): Claude's structured outputs reject an enum under a type list
    (400 "Enum value does not match declared type"); grammar decoders accept both forms."""
    t = dict(t)
    if "enum" in t:
        return {"anyOf": [t, {"type": "null"}]}
    t["type"] = [t["type"], "null"]
    return t


def _value_schema(f: Field) -> dict[str, Any]:
    if f.kind == "money":
        return {"type": ["object", "null"], "additionalProperties": False, "required": ["amount", "currency"],
                "properties": {"amount": {"type": "number"},
                               "currency": {"type": "string", "description": "ISO 4217 code, e.g. USD"}}}
    if f.kind == "int":
        return _nullable({"type": "integer"})
    if f.kind == "enum":
        return _nullable({"type": "string", "enum": list(f.values)})
    if f.kind == "date":
        return _nullable({"type": "string", "description": "YYYY-MM-DD"})
    return _nullable({"type": "string"})


def _obj(props: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "additionalProperties": False, "required": list(props), "properties": props}


QUOTE = {"type": "string", "description": "verbatim text copied from the document that states the value"}


def json_schema(doc_type: str) -> dict[str, Any]:
    """Output schema for one type: every property required (null when absent), additionalProperties false, so it
    is valid for strict structured outputs (Claude, OpenAI strict) and grammar decoding (vLLM xgrammar, Ollama)."""
    s = SCHEMAS[doc_type]
    props: dict[str, Any] = {}
    for f in s.fields:
        props[f.name] = _obj({"value": {**_value_schema(f), "description": f.help}, "quote": QUOTE})
    if s.parties:
        props["parties"] = {"type": "array", "description": "the organisations that are parties, max 4",
                            "items": _obj({"name": {"type": "string"},
                                           "role": _nullable({"type": "string", "enum": list(PARTY_ROLES)}),
                                           "quote": QUOTE})}
    if s.signatures:
        props["signatures"] = {"type": "array", "description": "completed signatures only (a person signed), max 4",
                               "items": _obj({"signer": {"type": "string", "description": "person's name"},
                                              "title": {"type": ["string", "null"]},
                                              "on_behalf_of": {"type": "string", "description": "organisation"},
                                              "date": {"type": ["string", "null"], "description": "YYYY-MM-DD"},
                                              "quote": QUOTE})}
    return _obj(props)


CLASSIFY_SCHEMA = _obj({
    "doc_type": {"type": "string", "enum": list(DOC_TYPES)},
    "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
})


@dataclass
class FieldValue:
    """One extracted value before storage (pipeline.py)."""
    field: str
    kind: str
    value: Any  # str | int | date iso str | (amount, currency)
    quote: str
    extractor: str
    qualifier: str | None = None  # party role; for a signature, the organisation signed for
    extra: dict[str, Any] = field(default_factory=dict)  # signature date, title
    verified: bool = False
    reason: str = ""
    confidence: float = 0.0
    span: tuple[int, int] | None = None
