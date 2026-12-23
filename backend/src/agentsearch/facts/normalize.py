"""Text normalisation and typed value parsers for fact verification and the rules tier (no LLM, no I/O).

Quote matching compares a `key`: NFKC, case-folded, with whitespace, hyphens and soft hyphens removed. That absorbs
PDF line wrapping ("on\\n2023-11-02"), de-hyphenation ("Okonkwo-\\nReyes") and spacing differences, and nothing
else: the quote's characters must still occur in order in the stored text.
"""
from __future__ import annotations

import re
import unicodedata
from datetime import date
from decimal import Decimal, InvalidOperation

_DROP = re.compile("[\\s­​\\-‐‑‒–—_*#`|>]+")
MIN_QUOTE_KEY = 4


def nfkc(s: str) -> str:
    return unicodedata.normalize("NFKC", s or "")


def key(s: str) -> str:
    return _DROP.sub("", nfkc(s).casefold())


def collapse(s: str) -> str:
    return re.sub(r"\s+", " ", nfkc(s)).strip()


class Located:
    """The document text with a key-space index, to find a quote and map it back to an exact span."""

    def __init__(self, text: str):
        self.text = text or ""
        chars, offs = [], []
        for i, ch in enumerate(nfkc(self.text)):
            for c in ch.casefold():
                if not _DROP.fullmatch(c):
                    chars.append(c)
                    offs.append(i)
        self.k = "".join(chars)
        self._offs = offs
        self._nfkc_len = len(nfkc(self.text))

    def find(self, quote: str) -> tuple[int, int] | None:
        """(start, end) in the NFKC text of the first occurrence of `quote` (key match), or None."""
        q = key(quote)
        if len(q) < MIN_QUOTE_KEY:
            return None
        i = self.k.find(q)
        if i < 0:
            return None
        return self._offs[i], self._offs[i + len(q) - 1] + 1

    def contains(self, quote: str) -> bool:
        return self.find(quote) is not None


# ---------------------------------------------------------------- numbers
_WORDS = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
          "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
          "sixteen": 16, "eighteen": 18, "twenty": 20, "twenty-four": 24, "thirty": 30, "thirty-six": 36,
          "forty-five": 45, "forty": 40, "forty-eight": 48, "fifty": 50, "sixty": 60, "seventy-five": 75,
          "ninety": 90, "hundred": 100, "a": 1, "an": 1}
_INT = re.compile(r"(?<![\w.,])(\d{1,3}(?:,\d{3})+|\d+)(?![\d,]*\.\d)(?!\w)")
_WORD_ALT = "|".join(sorted((k for k in _WORDS if len(k) > 2), key=len, reverse=True))
_WORD = re.compile(r"\b(" + _WORD_ALT + r")\b", re.IGNORECASE)


def ints_in(s: str) -> list[int]:
    s = nfkc(s)
    out = [int(m.group(1).replace(",", "")) for m in _INT.finditer(s)]
    out += [_WORDS[m.group(1).lower()] for m in _WORD.finditer(s)]
    return out


_DURATION = re.compile(r"(\d+|" + _WORD_ALT + r")\s*(?:\(\d+\)\s*)?(year|yr|month|mo|week|day)s?\b", re.IGNORECASE)


def months_in(s: str) -> list[int]:
    """Durations in the text, as months ("two (2) years" -> 24, "18 months" -> 18)."""
    out = []
    for m in _DURATION.finditer(nfkc(s)):
        n = m.group(1).lower()
        v = int(n) if n.isdigit() else _WORDS.get(n)
        if v is None:
            continue
        unit = m.group(2).lower()
        if unit in ("year", "yr"):
            out.append(v * 12)
        elif unit in ("month", "mo"):
            out.append(v)
    return out


def net_days_in(s: str) -> list[int]:
    out = [int(m.group(1)) for m in re.finditer(r"\bnet\s*(\d{1,3})\b", nfkc(s), re.IGNORECASE)]
    out += [int(m.group(1)) for m in re.finditer(r"\b(\d{1,3})\s*days\b", nfkc(s), re.IGNORECASE)]
    return out


# ---------------------------------------------------------------- money
_CUR_SYM = {"$": "USD", "US$": "USD", "USD": "USD", "€": "EUR", "EUR": "EUR", "£": "GBP", "GBP": "GBP",
            "CHF": "CHF", "CAD": "CAD", "C$": "CAD", "AUD": "AUD", "A$": "AUD", "JPY": "JPY", "¥": "JPY",
            "INR": "INR", "₹": "INR", "SEK": "SEK", "NOK": "NOK", "DKK": "DKK"}
_SYM = r"(US\$|C\$|A\$|USD|EUR|GBP|CHF|CAD|AUD|JPY|INR|SEK|NOK|DKK|\$|€|£|¥|₹)"
_NUM = r"(\d{1,3}(?:[,  ]\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
_SCALE = r"(?:\s?(million|mn|m|billion|bn|thousand|k)\b)?"
_MONEY_PRE = re.compile(_SYM + r"\s?" + _NUM + _SCALE, re.IGNORECASE)
_MONEY_POST = re.compile(_NUM + _SCALE + r"\s?(USD|EUR|GBP|CHF|CAD|AUD|JPY|INR|SEK|NOK|DKK)\b", re.IGNORECASE)
_SCALES = {"million": 10**6, "mn": 10**6, "m": 10**6, "billion": 10**9, "bn": 10**9, "thousand": 1000, "k": 1000}


def _dec(num: str, scale: str | None) -> Decimal | None:
    try:
        v = Decimal(re.sub(r"[,  ]", "", num))
    except InvalidOperation:
        return None
    if scale:
        v *= _SCALES[scale.lower()]
    return v.quantize(Decimal("0.01"))


def money_in(s: str) -> list[tuple[Decimal, str]]:
    """(amount, ISO currency) pairs stated in the text."""
    s = nfkc(s)
    out = []
    for m in _MONEY_PRE.finditer(s):
        v = _dec(m.group(2), m.group(3))
        if v is not None:
            out.append((v, _CUR_SYM.get(m.group(1).upper(), _CUR_SYM.get(m.group(1), "USD"))))
    for m in _MONEY_POST.finditer(s):
        v = _dec(m.group(1), m.group(2))
        if v is not None:
            out.append((v, m.group(3).upper()))
    return out


def to_money(v) -> tuple[Decimal, str] | None:
    """A model's {amount, currency} (or a rules tuple) -> (Decimal, CUR), None when unusable."""
    if v is None:
        return None
    if isinstance(v, dict):
        amt, cur = v.get("amount"), v.get("currency")
    elif isinstance(v, (list, tuple)) and len(v) == 2:
        amt, cur = v
    else:
        return None
    try:
        a = Decimal(str(amt)).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return None
    c = str(cur or "").strip().upper()
    c = _CUR_SYM.get(c, c)
    if not re.fullmatch(r"[A-Z]{3}", c):
        return None
    return a, c


# ---------------------------------------------------------------- dates
_MONTHS = {m: i + 1 for i, m in enumerate(("january", "february", "march", "april", "may", "june", "july", "august",
                                           "september", "october", "november", "december"))}
_MONTHS.update({k[:3]: v for k, v in list(_MONTHS.items())})
_MONTHS["sept"] = 9
_MON = r"(" + "|".join(sorted(_MONTHS, key=len, reverse=True)) + r")\.?"
_ISO = re.compile(r"\b(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})\b")
_DMY = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+" + _MON + r",?\s+(\d{4})\b", re.IGNORECASE)
_MDY = re.compile(r"\b" + _MON + r"\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b", re.IGNORECASE)
_NUMERIC = re.compile(r"\b(\d{1,2})[/.](\d{1,2})[/.](\d{4})\b")


def _mk(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None


def dates_in(s: str) -> list[date]:
    """Dates stated in the text. A numeric dd/mm/yyyy is ambiguous: both readings are returned."""
    s = nfkc(s)
    out: list[date | None] = []
    out += [_mk(int(a), int(b), int(c)) for a, b, c in _ISO.findall(s)]
    out += [_mk(int(y), _MONTHS[mo.lower()], int(d)) for d, mo, y in _DMY.findall(s)]
    out += [_mk(int(y), _MONTHS[mo.lower()], int(d)) for mo, d, y in _MDY.findall(s)]
    for a, b, y in _NUMERIC.findall(s):
        out += [_mk(int(y), int(b), int(a)), _mk(int(y), int(a), int(b))]
    return list(dict.fromkeys(d for d in out if d is not None))


def to_date(v) -> date | None:
    if isinstance(v, date):
        return v
    if not isinstance(v, str):
        return None
    m = re.fullmatch(r"\s*(\d{4})-(\d{2})-(\d{2})\s*", v)
    return _mk(int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


# ---------------------------------------------------------------- identifiers and names
def id_key(s: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", nfkc(s).upper())


LEGAL_SUFFIXES = {"inc", "incorporated", "ltd", "limited", "llc", "llp", "lp", "plc", "gmbh", "ag", "sa", "sas",
                  "bv", "nv", "corp", "corporation", "co", "company", "pty", "ab", "oy", "srl", "spa", "pc", "pllc"}
_TOKEN = re.compile(r"[^\W_]+(?:'[^\W_]+)?", re.UNICODE)


def name_tokens(s: str, drop_suffixes: bool = True) -> list[str]:
    s = nfkc(s).casefold().replace("&", " and ")
    toks = _TOKEN.findall(s)
    if drop_suffixes:
        while toks and toks[-1] in LEGAL_SUFFIXES:
            toks.pop()
    return toks


def name_norm(s: str) -> str:
    """Normalised organisation name: case-folded, '&' = 'and', punctuation and trailing legal suffixes dropped."""
    return " ".join(name_tokens(s))


def clean_party(s: str) -> str:
    """Trim a party name taken from a label line: role parentheses, trailing punctuation, a department after the
    legal suffix ("X, Inc., Accounts Receivable" -> "X, Inc.")."""
    s = collapse(s)
    s = re.sub(r"\s*\((?:the\s+)?[\"“']?[A-Z][\w ]{0,30}[\"”']?\)\s*$", "", s)  # "(the Customer)"
    m = re.match(r"^(.*?\b(?:Inc|Ltd|LLC|LLP|PLC|plc|GmbH|Corp|Limited|Corporation|Co)\b\.?)(?:,|\s|$)", s)
    if m:
        s = m.group(1)
    s = re.sub(r"[\s.,;:]+$", "", s)
    if re.search(r"\b(?:Inc|Ltd|Corp|Co)$", s):
        s += "."
    return s.strip()


def person_tokens(s: str) -> list[str]:
    s = re.sub(r"\b(?:mr|mrs|ms|dr|prof)\.?\s+", "", nfkc(s).casefold())
    return _TOKEN.findall(s.replace("-", " "))
