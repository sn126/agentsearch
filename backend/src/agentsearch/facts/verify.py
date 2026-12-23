"""Model-independent verification of one extracted value ("verification is the safety net").

1. The quote must occur in the stored document text (normalize.Located: NFKC, case-folded, whitespace and hyphens
   ignored), which fixes its span.
2. The value must be re-derivable from the quote by a typed parser: dates, amounts with currency, integers and
   durations, identifiers, names (every token present), enums through a closed synonym table.
A value that fails either check is kept with `verified = False` and a reason; query_documents never uses it for an
exact answer. Small models copy quotes correctly far more often than they normalise values correctly, which is
why the second check matters.
"""
from __future__ import annotations

import re
from decimal import Decimal

from agentsearch.facts import normalize as N
from agentsearch.facts.schemas import FieldValue

# enum value -> phrases that support it (word-bounded, case-insensitive); NEG: phrases that contradict it
SYNONYMS: dict[str, dict[str, tuple[str, ...]]] = {
    "invoice.status": {
        "paid": ("paid", "payment received", "settled", "received in full"),
        "sent": ("sent", "awaiting payment", "not yet due", "issued", "outstanding", "open"),
        "overdue": ("overdue", "past due", "not received by the due date", "late payment", "delinquent"),
        "void": ("void", "voided", "cancelled", "canceled", "do not pay"),
        "draft": ("draft",),
    },
    "contract.status": {
        "signed": ("signed", "executed", "signature", "countersigned"),
        "draft": ("draft", "not for signature", "redline", "unsigned", "not signed", "under negotiation", "____"),
        "terminated": ("terminated", "termination"),
        "expired": ("expired",),
    },
    "contract.contract_kind": {
        "nda": ("non-disclosure", "nondisclosure", "nda", "confidentiality agreement"),
        "msa": ("master services agreement", "master service agreement", "msa", "master agreement"),
        "pilot": ("pilot",),
        "sow": ("statement of work", "sow"),
        "dpa": ("data processing agreement", "data processing addendum", "dpa"),
        "engagement_letter": ("engagement letter", "letter of engagement"),
        "amendment": ("amendment", "addendum"),
        "order_form": ("order form",),
        "other": ("agreement", "contract"),
    },
    "contract.auto_renew": {
        "yes": ("renews automatically", "renew automatically", "automatically renew", "automatically renews",
                "auto-renews", "auto-renewal: yes", "automatic renewal: yes", "auto-renew: yes", "autorenewal: yes"),
        "no": ("does not renew", "will not renew", "shall not renew", "not renew automatically", "no automatic renewal",
               "expires without renewal", "auto-renewal: no", "automatic renewal: no", "auto-renew: no",
               "autorenewal: no"),
    },
    "security_assessment.risk_rating": {r: (r,) for r in ("low", "medium", "high", "critical")},
    "policy.status": {
        "current": ("current", "in force", "in effect", "effective", "supersedes"),
        "superseded": ("superseded", "replaced by", "archived", "retired"),
        "draft": ("draft",),
    },
    "ticket.status": {"open": ("open", "new"), "in_progress": ("in progress", "in-progress", "working"),
                      "resolved": ("resolved", "fixed"), "closed": ("closed",)},
    "ticket.priority": {r: (r, f"p{i}", f"sev{i}", f"severity {i}") for i, r in
                        enumerate(("critical", "high", "medium", "low"), start=1)},
    "party.role": {
        "customer": ("customer", "client", "bill to", "billed to", "buyer", "licensee", "purchaser"),
        "supplier": ("supplier", "vendor", "provider", "seller", "licensor", "contractor", "service provider"),
        "client": ("client",),
        "controller": ("controller",),
        "processor": ("processor",),
        "other": (),
    },
}
NEGATIVE: dict[str, dict[str, tuple[str, ...]]] = {
    # a blank signature line ("Signed for X: ____") or a draft marker never supports "signed"
    "contract.status": {"signed": ("____", "draft", "not for signature", "not signed", "unsigned")},
    "policy.status": {"current": ("superseded",)},
    "contract.auto_renew": {"yes": ("does not", "will not", "shall not", "no automatic")},
    "invoice.status": {"sent": ("void", "paid", "overdue"), "paid": ("unpaid", "not paid", "not received")},
}


def _has(phrase: str, text: str) -> bool:
    if not phrase:
        return False
    if not phrase[0].isalnum():
        return phrase in text
    return re.search(r"(?<![a-z0-9])" + re.escape(phrase) + r"(?![a-z0-9])", text) is not None


def enum_supported(scope: str, value: str, quote: str) -> bool:
    q = N.collapse(quote).casefold()
    syn = SYNONYMS.get(scope, {}).get(value)
    if syn is None:
        return False
    if any(_has(p, q) for p in NEGATIVE.get(scope, {}).get(value, ())):
        return False
    return any(_has(p, q) for p in syn)


NOT_A_NAME = {"its", "the", "a", "an", "authorised", "authorized", "signatory", "representative", "duly", "by",
              "for", "on", "behalf", "of", "signed", "signature", "name", "title", "date", "inc", "ltd", "llc", "llp"}


def looks_like_person(value: str) -> bool:
    """A person's name as written: 2-5 words, each capitalised, none a role word ("its authorised signatory")."""
    words = N.collapse(value).replace("-", " ").split()
    return (2 <= len(words) <= 5 and all(w[:1].isupper() for w in words)
            and not any(w.casefold().strip(".,") in NOT_A_NAME for w in words))


def name_supported(value: str, quote: str, person: bool = False) -> bool:
    toks = N.person_tokens(value) if person else N.name_tokens(value, drop_suffixes=True)
    if not toks:
        return False
    qt = set(N.person_tokens(quote) if person else N.name_tokens(quote, drop_suffixes=False))
    return all(t in qt for t in toks)


def check(fv: FieldValue, doc_type: str, located: N.Located) -> FieldValue:
    """Verify in place and return fv. Sets verified, reason, span, confidence."""
    span = located.find(fv.quote or "")
    if span is None:
        fv.verified, fv.reason = False, "quote_not_found"
        return fv
    fv.span = span
    ok, reason = _value_ok(fv, doc_type)
    fv.verified, fv.reason = ok, "" if ok else reason
    if ok:
        fv.confidence = max(fv.confidence, 0.9)
    return fv


def _value_ok(fv: FieldValue, doc_type: str) -> tuple[bool, str]:
    q, v, k = fv.quote, fv.value, fv.kind
    if v is None or v == "":
        return False, "empty"
    if k == "date":
        d = N.to_date(v)
        if d is None:
            return False, "bad_date"
        return (d in N.dates_in(q)), "date_not_in_quote"
    if k == "money":
        m = N.to_money(v)
        if m is None:
            return False, "bad_money"
        amt, cur = m
        found = N.money_in(q)
        if any(a == amt and c == cur for a, c in found):
            return True, ""
        return False, "amount_not_in_quote" if not any(a == amt for a, _ in found) else "currency_mismatch"
    if k == "int":
        try:
            n = int(v)
        except (TypeError, ValueError):
            return False, "bad_int"
        cands = set(N.ints_in(q))
        if fv.field == "term_months":
            cands = set(N.months_in(q))
        elif fv.field == "payment_terms_days":
            cands = set(N.net_days_in(q))
        return (n in cands), "int_not_in_quote"
    if k == "id":
        vk = N.id_key(str(v))
        return (len(vk) >= 3 and vk in N.id_key(q)), "id_not_in_quote"
    if k == "enum":
        scope = "party.role" if fv.field == "party.role" else f"{doc_type}.{fv.field}"
        return enum_supported(scope, str(v).lower(), q), "enum_not_supported"
    if k == "party":
        return name_supported(str(v), q), "name_not_in_quote"
    if k == "person":
        if not looks_like_person(str(v)):
            return False, "not_a_person_name"
        return name_supported(str(v), q, person=True), "name_not_in_quote"
    if k == "text":
        vt = set(N.name_tokens(str(v), drop_suffixes=False))
        qt = set(N.name_tokens(q, drop_suffixes=False))
        return (bool(vt) and len(vt & qt) / len(vt) >= 0.8), "text_not_in_quote"
    return False, "unknown_kind"


def check_signature(fv: FieldValue, located: N.Located) -> FieldValue:
    """A signature: signer (person) and on_behalf_of (party) must both be in the quote, and its date when given.
    A blank signature line never verifies."""
    span = located.find(fv.quote or "")
    if span is None:
        fv.verified, fv.reason = False, "quote_not_found"
        return fv
    fv.span = span
    q = fv.quote
    if "__" in q or not looks_like_person(str(fv.value or "")) or not name_supported(str(fv.value or ""), q,
                                                                                       person=True):
        fv.verified, fv.reason = False, "signer_not_in_quote"
        return fv
    if fv.qualifier and not name_supported(fv.qualifier, q):
        fv.qualifier = None  # the organisation is not in the quote: keep the signature, drop the attribution
    d = fv.extra.get("date")
    if d is not None and N.to_date(d) not in N.dates_in(q):
        fv.extra["date"] = None
    fv.verified, fv.reason, fv.confidence = True, "", max(fv.confidence, 0.9)
    return fv


def check_party(fv: FieldValue, located: N.Located) -> FieldValue:
    span = located.find(fv.quote or "")
    if span is None or not name_supported(str(fv.value or ""), fv.quote):
        fv.verified, fv.reason = False, "quote_not_found" if span is None else "name_not_in_quote"
        return fv
    fv.span = span
    if fv.qualifier and not enum_supported("party.role", fv.qualifier, fv.quote):
        fv.qualifier = None  # role not stated in the quote: keep the party without a role
    fv.verified, fv.reason, fv.confidence = True, "", max(fv.confidence, 0.9)
    return fv


def same_value(kind: str, a, b) -> bool:
    """Do two extracted values agree (rules vs LLM)?"""
    if a is None or b is None:
        return False
    if kind == "money":
        return N.to_money(a) == N.to_money(b)
    if kind == "date":
        return N.to_date(a) == N.to_date(b)
    if kind == "int":
        try:
            return int(a) == int(b)
        except (TypeError, ValueError):
            return False
    if kind == "id":
        return N.id_key(str(a)) == N.id_key(str(b))
    if kind == "party":
        return N.name_norm(str(a)) == N.name_norm(str(b))
    if kind == "person":
        return N.person_tokens(str(a)) == N.person_tokens(str(b))
    return N.collapse(str(a)).casefold() == N.collapse(str(b)).casefold()


def amount_of(v) -> Decimal | None:
    m = N.to_money(v)
    return m[0] if m else None
