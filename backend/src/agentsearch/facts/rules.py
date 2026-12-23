"""T0: classification and extraction by rules (no LLM). Precision first: a rule fires only on an explicit label or a
fixed phrase, and its quote is the matched span of the stored text, so every value is verifiable.

Classifier: weighted signals from the title/path and the head of the text; the strongest type wins when its score
and margin are high enough, else the document is `low` confidence (an LLM tier may classify it; T0 leaves it
unclassified). A document with no signal for any extractable type is `other`.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from agentsearch.facts import normalize as N
from agentsearch.facts.schemas import FieldValue

RULES = "rules"


@dataclass
class Classification:
    doc_type: str
    confidence: str  # high | medium | low
    scores: dict[str, int]
    classifier: str = RULES


# (pattern, weight) on title + path, and on the first ~600 characters of text
_TITLE: dict[str, list[tuple[str, int]]] = {
    "invoice": [(r"\binvoices?\b|\binv[_ -]?\d", 4)],
    "purchase_order": [(r"purchase[ _-]orders?\b|\bpo[ _-]\d", 4)],
    "contract": [((r"\b(?:nda|msa|sow|dpa|agreements?|contracts?|engagement letter|redline|addendum|amendment|"
                  r"statement of work|non-disclosure|order form)\b|\bsow[ _-]\d"), 4)],
    "security_assessment": [(r"\b(?:security|risk|vendor)\b.*\bassessment\b|\bassessment\b.*\b(?:security|risk)\b", 4)],
    "policy": [(r"\bpolic(?:y|ies)\b|\bcode of conduct\b", 4)],
    "ticket": [(r"\btickets?\b|\bincident[ _-]?#?\d|\b[A-Z]{2,6}-\d{2,6}\b.*\b(?:bug|issue)\b", 4)],
    "other": [((r"\b(?:minutes|memo|notes?|notice|review|plan|summary|report|press release|brief|checklist|chart|"
               r"directory|bands|offer letter|careers|overview|hold)\b|\bstatement\b(?! of work)"), 3)],
}
_HEAD: dict[str, list[tuple[str, int]]] = {
    "invoice": [(r"\binvoice\b", 2), (r"\bbill(?:ed)? to\b", 2), (r"\bamount due\b", 2), (r"\binvoice (?:date|no|number)",
                                                                                         1)],
    "purchase_order": [(r"\bpurchase order\b", 3), (r"\bpo (?:date|number)\b", 1)],
    "contract": [(r"\bagreement\b|\bstatement of work\b|\bengagement letter\b", 2), (r"\bsigned for\b", 1),
                 (r"\bbetween\b.{3,160}\band\b", 1), (r"\beffective date\b|\bhereinafter\b|\bentered into\b", 1)],
    "security_assessment": [(r"\brisk rating\b", 3), (r"\bsecurity assessment\b", 2)],
    "policy": [(r"^\W*[^\n]*\bpolicy\b", 2)],
    "ticket": [(r"\bticket\b", 2), (r"\bpriority\s*:", 1), (r"\bassignee\s*:", 1)],
    "other": [(r"\bminutes of\b|\bprivileged\b|\boffer of employment\b|\bpublished\b", 2)],
}
EXTRACTABLE = ("invoice", "purchase_order", "contract", "security_assessment", "policy", "ticket")


def classify(title: str, text: str, path: str = "") -> Classification:
    h = f"{title} {path}".casefold().replace("_", " ")
    t = N.nfkc(text[:600]).casefold()
    scores: dict[str, int] = {}
    for typ in (*EXTRACTABLE, "other"):
        s = sum(w for p, w in _TITLE.get(typ, []) if re.search(p, h, re.IGNORECASE))
        s += sum(w for p, w in _HEAD.get(typ, []) if re.search(p, t, re.IGNORECASE | re.MULTILINE))
        scores[typ] = s
    ranked = sorted(EXTRACTABLE, key=lambda k: -scores[k])
    best, second = ranked[0], ranked[1]
    b, margin = scores[best], scores[best] - max(scores[second], scores["other"])
    if b == 0:
        return Classification("other", "medium" if scores["other"] == 0 else "high", scores)
    if b >= 5 and margin >= 3:
        return Classification(best, "high", scores)
    if b >= 4 and margin >= 2:
        return Classification(best, "medium", scores)
    if scores["other"] >= b + 2:
        return Classification("other", "medium", scores)
    return Classification(best, "low", scores)


# ---------------------------------------------------------------- extraction helpers

def _label(text: str, labels: str) -> list[tuple[re.Match, str]]:
    """`Label: value` lines (label at line start, case-insensitive). -> [(match, value)]."""
    pat = re.compile(r"^[ \t#*>-]*(?:" + labels + r")\s*[:#]\s*(?P<v>[^\n]+)$", re.IGNORECASE | re.MULTILINE)
    return [(m, m.group("v").strip()) for m in pat.finditer(text)]


def _fv(field: str, kind: str, value, m: re.Match | str, **kw) -> FieldValue:
    quote = m.group(0).strip() if isinstance(m, re.Match) else m
    return FieldValue(field=field, kind=kind, value=value, quote=quote, extractor=RULES, confidence=0.8, **kw)


def _first_date(field: str, text: str, labels: str) -> FieldValue | None:
    for m, v in _label(text, labels):
        ds = N.dates_in(v)
        if ds:
            return _fv(field, "date", ds[0].isoformat(), m)
    return None


def _first_money(field: str, text: str, labels: str) -> FieldValue | None:
    for m, v in _label(text, labels):
        ms = N.money_in(v)
        if ms:
            return _fv(field, "money", [str(ms[0][0]), ms[0][1]], m)
    return None


def _party(field: str, text: str, labels: str) -> FieldValue | None:
    for m, v in _label(text, labels):
        name = N.clean_party(re.split(r"\.\s+[A-Z][a-z]+:", v)[0])
        if len(N.name_tokens(name)) >= 1 and len(name) >= 2:
            return _fv(field, "party", name, m)
    return None


def _net_days(text: str) -> FieldValue | None:
    for m, v in _label(text, r"payment terms|terms"):
        ds = N.net_days_in(v)
        if ds:
            return _fv("payment_terms_days", "int", ds[0], m)
    return None


_STATUS_WORDS = {
    "invoice": [("void", r"\bvoid(?:ed)?\b|\bcancel+ed\b"), ("overdue", r"\boverdue\b|\bpast due\b"),
                ("paid", r"\bpaid\b|\bpayment received\b"), ("sent", r"\bsent\b|\bawaiting payment\b"),
                ("draft", r"\bdraft\b")],
    "ticket": [("in_progress", r"\bin[ -]progress\b"), ("resolved", r"\bresolved\b"), ("closed", r"\bclosed\b"),
               ("open", r"\bopen\b")],
}


def _status(doc_type: str, text: str) -> FieldValue | None:
    for m, v in _label(text, r"status(?: as of [^:\n]{1,30})?"):
        lv = v.casefold()
        for val, pat in _STATUS_WORDS[doc_type]:
            if re.search(pat, lv):
                return _fv("status", "enum", val, m)
    return None


_ID = r"[A-Z]{2,6}[-_ ]?\d{2,4}(?:[-_ ]\d{2,6})?"


def _id(field: str, text: str, heading_word: str, labels: str) -> FieldValue | None:
    m = re.search(r"^[ \t#*]*" + heading_word + r"\s*(?:no\.?|number|#)?\s*:?\s*(" + _ID + r")\b", text,
                  re.IGNORECASE | re.MULTILINE)
    if m:
        return _fv(field, "id", m.group(1).upper(), m)
    for m, v in _label(text, labels):
        mm = re.search(_ID, v)
        if mm:
            return _fv(field, "id", mm.group(0).upper(), m)
    return None


_PERSON = r"[A-Z][\w'’]+(?:[ -][A-Z][\w'’]+){1,3}"


def _person(field: str, text: str, labels: str) -> FieldValue | None:
    for m, v in _label(text, labels):
        mm = re.match(r"\s*(" + _PERSON + r")", v)
        if mm:
            return _fv(field, "person", mm.group(1), m)
    return None


# ---------------------------------------------------------------- per type

def extract(doc_type: str, title: str, text: str) -> list[FieldValue]:
    fn = _EXTRACTORS.get(doc_type)
    return [f for f in (fn(title, text) if fn else []) if f is not None]


def _invoice(title: str, text: str) -> list[FieldValue | None]:
    return [
        _id("invoice_number", text, "invoice", r"invoice (?:no\.?|number|#)"),
        _party("issuer", text, r"from|issued by|seller"),
        _party("customer", text, r"bill(?:ed)? to|customer|sold to"),
        _first_date("invoice_date", text, r"invoice date|date of issue|issue date"),
        _first_date("due_date", text, r"due date|payment due"),
        _net_days(text),
        _first_money("amount", text, r"amount due|total due|total amount|amount|total"),
        _status("invoice", text),
    ]


def _po(title: str, text: str) -> list[FieldValue | None]:
    return [
        _id("po_number", text, "purchase order", r"po (?:no\.?|number|#)|purchase order (?:no\.?|number)"),
        _party("buyer", text, r"buyer|purchaser|bill to"),
        _party("supplier", text, r"supplier|vendor|seller"),
        _first_date("po_date", text, r"po date|order date|date"),
        _first_money("total", text, r"total|order total|amount"),
        _person("approver", text, r"approved by|approver"),
    ]


_KIND = [("nda", r"non-?disclosure|\bnda\b"), ("msa", r"master services? agreement|\bmsa\b"),
         ("pilot", r"\bpilot agreement\b"), ("sow", r"statement of work|\bsow\b"),
         ("dpa", r"data processing (?:agreement|addendum)|\bdpa\b"),
         ("engagement_letter", r"engagement letter|letter of engagement"), ("amendment", r"\bamendment\b|\baddendum\b"),
         ("order_form", r"\border form\b")]
_SIG = re.compile(r"Signed for\s+(?P<party>[^\n]{2,120}?)\s+by\s+(?P<name>" + _PERSON.replace(" -", r"\s-") +
                  r")\s*,\s*(?P<title>[^,\n]{2,60}),\s+on\s+(?P<date>\d{4}-\d{2}-\d{2}|\d{1,2}\s+\w+\s+\d{4})",
                  re.MULTILINE)
_BETWEEN = re.compile(r"\bbetween\s+(?P<a>[^\n]{2,120}?)\s+and\s+(?P<b>[^\n]{2,120}?)(?=\s*(?:\.+\s+[A-Z][a-z]|\.+\s*$|"
                      r",\s+on\b|\s+on\s+\d|\s*$))", re.IGNORECASE | re.MULTILINE)
_ROLE = re.compile(r"\((?:the\s+)?[\"“]?(Customer|Supplier|Client|Vendor|Provider|Controller|Processor)[\"”]?\)", re.IGNORECASE)
_ROLE_MAP = {"customer": "customer", "client": "client", "supplier": "supplier", "vendor": "supplier",
             "provider": "supplier", "controller": "controller", "processor": "processor"}


def _contract(title: str, text: str) -> list[FieldValue | None]:
    out: list[FieldValue | None] = []
    head = text.lstrip().split("\n", 1)[0]
    flat = N.collapse(text)  # PDF extraction wraps sentences; quotes from here still match (whitespace-blind)
    for val, pat in _KIND:
        if re.search(pat, head, re.IGNORECASE):
            out.append(_fv("contract_kind", "enum", val, head.strip()))
            break
    # status: a dated signature by a named person = signed; a draft marker or blank signature line = draft
    sigs = list(_SIG.finditer(flat))
    draft = re.search(r"^[^\n]*(?:\bDRAFT\b|NOT FOR SIGNATURE|\bREDLINE\b|not signed)[^\n]*$", text, re.MULTILINE)
    if draft and not sigs:
        out.append(_fv("status", "enum", "draft", draft))
    elif sigs and not draft:
        out.append(_fv("status", "enum", "signed", sigs[0]))
    for m in sigs:
        ds = N.dates_in(m.group("date"))
        out.append(_fv("signature", "person", N.collapse(m.group("name")), m, qualifier=N.clean_party(m.group("party")),
                       extra={"date": ds[0].isoformat() if ds else None, "title": N.collapse(m.group("title"))}))
    eff = (_first_date("effective_date", text, r"effective date|effective|commencement date|sow date|start date")
           or _inline_date(flat) or _entered_on(flat))
    out.append(eff)
    out.append(_net_days(text))
    for m in re.finditer(r"\bTerm\s*:\s*([^.;]{1,80})", flat):
        ms = N.months_in(m.group(1))
        if ms:
            out.append(_fv("term_months", "int", ms[0], m))
            break
    out.append(_first_money("fee", text, r"pilot fee|fixed fee[^:\n]{0,30}|fee|contract value|total fee"))
    out.append(_first_date("renewal_date", text, r"(?:next )?renewal date|renews on|term end date|end of (?:the )?"
                                                 r"(?:current |initial )?term|expiry date|expiration date"))
    out.append(_auto_renew(text, flat))
    out.extend(_parties(flat))
    return out


_RENEW_YES = r"\b(?:renews|renew|shall renew|will renew) automatically\b|\bautomatically renews?\b"
_RENEW_NO = (r"\b(?:does|shall|will) not (?:auto(?:matically)?[- ]?)?renew\b|\bwill not renew automatically\b|"
             r"\bno automatic renewal\b|\bexpires? without renewal\b")


def _auto_renew(text: str, flat: str) -> FieldValue | None:
    """`Auto-renewal: Yes/No` (label), else a fixed phrase ("renews automatically" / "does not renew")."""
    for m, v in _label(text, r"auto(?:matic)?[- ]?renew(?:al|s)?"):
        lv = v.casefold()
        if re.match(r"\s*(?:yes|y|true|on)\b", lv):
            return _fv("auto_renew", "enum", "yes", m)
        if re.match(r"\s*(?:no|n|false|off|none)\b", lv):
            return _fv("auto_renew", "enum", "no", m)
    no = re.search(_RENEW_NO, flat, re.IGNORECASE)
    yes = re.search(_RENEW_YES, flat, re.IGNORECASE)
    if yes and not no:
        return _fv("auto_renew", "enum", "yes", yes)
    if no and not yes:
        return _fv("auto_renew", "enum", "no", no)
    return None


def _inline_date(flat: str) -> FieldValue | None:
    m = re.search(r"\b(?:Effective date|SOW date|Commencement date)\s*:\s*(\d{4}-\d{2}-\d{2})", flat, re.IGNORECASE)
    return _fv("effective_date", "date", m.group(1), m) if m else None


def _entered_on(text: str) -> FieldValue | None:
    m = re.search(r"\b(?:entered into|made|dated)\s+(?:as of\s+)?on\s+(\d{4}-\d{2}-\d{2})", text, re.IGNORECASE)
    if m:
        return _fv("effective_date", "date", m.group(1), m)
    m = re.search(r"\bis made between\b[^\n]{0,240}?\bon\s+(\d{4}-\d{2}-\d{2})", text, re.IGNORECASE)
    return _fv("effective_date", "date", m.group(1), m) if m else None


def _parties(text: str) -> list[FieldValue]:
    out: list[FieldValue] = []
    seen: set[str] = set()

    def add(name: str, role: str | None, m: re.Match) -> None:
        n = N.clean_party(name)
        k = N.name_norm(n)
        if not k or k in seen or len(k) < 2:
            return
        seen.add(k)
        out.append(_fv("party", "party", n, m, qualifier=role))

    for m in _BETWEEN.finditer(text):
        for side in ("a", "b"):
            raw = m.group(side)
            r = _ROLE.search(raw)
            add(_ROLE.sub("", raw), _ROLE_MAP.get(r.group(1).lower()) if r else None, m)
        break
    for lab, role in (("customer", "customer"), ("client", "client"), ("supplier", "supplier"),
                      ("vendor", "supplier"), ("controller", "controller"), ("processor", "processor")):
        for m in re.finditer(r"(?<![\w-])" + lab + r"\s*:\s*(?P<v>[^:]{2,120}?)(?=\.+\s+[A-Z]|\.+\s*$|;|$)", text,
                             re.IGNORECASE | re.MULTILINE):
            add(m.group("v"), role, m)
    for m in re.finditer(r"(?:^|[.;]\s+)Parties\s*:\s*(?P<a>[^:]{2,120}?)\s+and\s+(?P<b>[^:]{2,120}?)"
                         r"(?=\.+\s+[A-Z]|\.+\s*$|$)", text, re.IGNORECASE | re.MULTILINE):
        add(m.group("a"), None, m)
        add(m.group("b"), None, m)
    # signature blocks name the parties ("Signed for X by ...", "Signed for X: ____")
    for m in re.finditer(r"Signed for\s+(?P<v>[^:]{2,120}?)(?:\s+by\b|\s*:)", text):
        add(m.group("v"), None, m)
    return out


def _assessment(title: str, text: str) -> list[FieldValue | None]:
    out = [_first_date("assessment_date", text, r"assessment date|date of assessment|date"),
           _person("assessor", text, r"assessor|assessed by|reviewer")]
    for m, v in _label(text, r"(?:overall )?risk rating|risk level|overall risk"):
        mm = re.search(r"\b(low|medium|high|critical)\b", v, re.IGNORECASE)
        if mm:
            out.append(_fv("risk_rating", "enum", mm.group(1).lower(), m))
            break
    h = re.search(r"^[ \t#*]*(?:vendor\s+)?(?:security|risk)\s+assessment\s*[:\-–]\s*(?P<v>[^\n]+)$", text, re.IGNORECASE | re.MULTILINE)
    if h:
        out.append(_fv("vendor", "party", N.clean_party(h.group("v")), h))
    else:
        out.append(_party("vendor", text, r"vendor|supplier"))
    for m, v in _label(text, r"service in scope|service|scope"):
        out.append(_fv("service", "text", re.sub(r"[.\s]+$", "", v), m))
        break
    return out


def _policy(title: str, text: str) -> list[FieldValue | None]:
    out: list[FieldValue | None] = []
    head = re.search(r"^[ \t#*]*(?P<v>[^\n]*\b(?:polic(?:y|ies)|code of conduct)\b[^\n]*)$", text, re.IGNORECASE | re.MULTILINE)
    if head:
        name = re.sub(r"\s*\((?:version|v)\s*\d+\)|\s*-\s*superseded.*$", "", head.group("v"), flags=re.IGNORECASE).strip()
        out.append(_fv("policy_name", "text", name, head))
        mv = re.search(r"\((?:version|v)\s*(\d+)\)|\bversion\s+(\d+)\b", head.group("v"), re.IGNORECASE)
        if mv:
            out.append(_fv("version", "int", int(mv.group(1) or mv.group(2)), head))
        if re.search(r"\bsuperseded\b", head.group("v"), re.IGNORECASE):
            out.append(_fv("status", "enum", "superseded", head))
    m = re.search(r"^[^\n]*\beffective\b\s*(?:date)?\s*[:]?\s*(\d{4}-\d{2}-\d{2})[^\n]*$", text, re.IGNORECASE | re.MULTILINE)
    if m:
        out.append(_fv("effective_date", "date", m.group(1), m))
        if re.search(r"\bsupersedes\b", m.group(0), re.IGNORECASE) and not any(f and f.field == "status" for f in out):
            out.append(_fv("status", "enum", "current", m))
    out.append(_person("owner", text, r"owner|policy owner"))
    return out


def _ticket(title: str, text: str) -> list[FieldValue | None]:
    return [
        _id("ticket_id", text, "ticket", r"ticket (?:no\.?|number|id|#)|id"),
        _status("ticket", text),
        _person("assignee", text, r"assignee|assigned to"),
        _person("reporter", text, r"reporter|reported by|opened by"),
        _first_date("opened_date", text, r"opened|created|date opened|reported"),
        _party("customer", text, r"customer|account"),
    ]


_EXTRACTORS = {"invoice": _invoice, "purchase_order": _po, "contract": _contract,
               "security_assessment": _assessment, "policy": _policy, "ticket": _ticket}
