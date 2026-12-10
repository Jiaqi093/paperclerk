"""Source check: is each extracted company, amount and date actually written in the document?

A value that can't be found may be made up, so the document goes to human review instead of
straight into the library. F2 runs this on every extraction; F6 runs the same check to decide
whether a fabricated value would have slipped through. Values are matched in the forms
documents use ("$1,200.00" for 1200, "25 Nov 2026" for 2026-11-25), never by fuzzy guessing:
a miss only costs a review.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import date
from decimal import Decimal, InvalidOperation
from functools import lru_cache

from paperclerk.extract.schemas import Extraction

# Fields that are always written on a document, so they must be found in its text.
LITERAL_FIELDS = ("vendor", "amount", "issue_date", "due_date")

# Legal-form words dropped from the end of a company name: "Origin Energy Pty Ltd" = "Origin
# Energy". Only trailing words, so "Co-op Insurance" keeps its "co". Malaysian forms too:
# "Sdn Bhd" (Sendirian Berhad), "Bhd", "S/B".
_LEGAL_SUFFIXES = frozenset(
    "pty ltd limited inc incorporated llc plc corp corporation co company gmbh ag sa bv nv pte"
    " lp llp sdn bhd sendirian berhad".split()
)
# Written forms that aren't single words: "S/B" or "S/BHD" means Sdn Bhd; "(M)" or "(Malaysia)"
# before the legal form, as in "AEON CO. (M) BHD", is dropped. Applied to the name and the text
# alike, so "ABC S/B (Kepong)" is still found in a text that prints it that way.
_SLASH_SDN_BHD = re.compile(r"(?<![\w'’])s\s*/\s*b(?:hd)?\b", re.IGNORECASE)
# Only before a legal form, so "Length (m) Width (m)" in a table keeps its unit.
_COUNTRY_MARK = re.compile(r"\(\s*(?:m|malaysia)\s*\)(?=\s*(?:sdn|bhd|berhad)\b)", re.IGNORECASE)


def _company_words(text: str) -> list[str]:
    return _words(_COUNTRY_MARK.sub(" ", _SLASH_SDN_BHD.sub(" bhd ", text)))


def _words(text: str) -> list[str]:
    text = unicodedata.normalize("NFKC", text).casefold().replace("&", " and ")
    return re.findall(r"[^\W_]+", text)


def normalize_vendor(name: str) -> str:
    """Company name reduced to the words that identify it."""
    words = _company_words(name)
    while len(words) > 1 and words[-1] in _LEGAL_SUFFIXES:
        words.pop()
    if len(words) > 1 and words[0] == "the":
        words.pop(0)
    return " ".join(words)


# Words that say nothing about which company it is: a name made only of these never counts
# as found ("Pty Ltd", "The", "And Co").
_GENERIC = _LEGAL_SUFFIXES | {
    "the", "and", "of", "bank", "energy", "insurance", "services", "group", "account", "online",
}  # fmt: skip


def vendor_in_text(vendor: str, text: str) -> bool:
    name = normalize_vendor(vendor)
    if not any(len(w) >= 2 and w not in _GENERIC for w in name.split()):
        return False
    return f" {name} " in f" {' '.join(_company_words(text))} "


# A number as printed: 1,200.00 / 1200.5 / 1.200,00 (European) / 214. Not part of a longer
# run such as a date ("24.10.2026"), a version ("1.2.3") or a space-grouped number ("1 200,00",
# where "200,00" alone would look like an amount).
_NUMBER = re.compile(
    r"(?<![\d.,])(?<!\d[ \u00a0\u202f])"
    r"(?:\d{1,3}(?:[.,]\d{3})+(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?)(?![.,]?\d)"
)
_CURRENCY = r"(?:[$€£¥]|\b(?:AUD|USD|EUR|GBP|NZD|CAD|JPY|CNY|RMB|SGD|HKD|CHF|INR)\b)"
_CURRENCY_BEFORE = re.compile(_CURRENCY + r"\s*-?\s*$", re.IGNORECASE)
_CURRENCY_AFTER = re.compile(r"^\s*" + _CURRENCY, re.IGNORECASE)
# A unit or time after the number: a usage figure or a clock time, not money. A letter that
# starts a dotted abbreviation isn't a unit: "164.00 G.S.T." is money, not grams. Only a real
# abbreviation (letter, dot, letter, dot) counts, so "214.37 kWh.Total" is still a unit, and
# "m.p.h." and "g.s.m." are units spelled with dots.
_UNIT_AFTER = re.compile(
    r"^\s*(?:%|:\d|(?:kwh|kw|mwh|mj|gj|gb|mb|tb|kg|g|l|ml|km|m|c|cents?|units?|days?|hours?|hrs?"
    r"|am|pm)\b(?!\.(?!p\.h|s\.m)[a-z]\.))",
    re.IGNORECASE,
)


def _parse_number(token: str) -> Decimal | None:
    # The last separator followed by 1–2 digits is the decimal point; the others group thousands.
    m = re.match(r"^(.*?)(?:([.,])(\d{1,2}))?$", token)
    if m is None:
        return None
    whole, _, frac = m.groups()
    whole = re.sub(r"[.,]", "", whole)
    try:
        return Decimal(f"{whole}.{frac}" if frac else whole)
    except InvalidOperation:
        return None


def _looks_like_money(text: str, m: re.Match[str]) -> bool:
    """Next to a currency ("$214", "214 AUD"), or printed with cents ("214.37", "1.200,00") and
    not followed by a unit ("214.37 kWh", "10.50%"). A bare integer is too often something
    else: a year, a postcode, part of a phone number."""
    if _CURRENCY_BEFORE.search(text[max(0, m.start() - 6) : m.start()]) or _CURRENCY_AFTER.match(
        text[m.end() : m.end() + 6]
    ):
        return True
    return bool(re.search(r"[.,]\d{2}$", m.group())) and not _UNIT_AFTER.match(
        text[m.end() : m.end() + 8]
    )


def amount_in_text(amount: float, text: str) -> bool:
    target = Decimal(str(amount))
    if target != target.quantize(Decimal("0.01")):
        return False  # more than 2 decimals: no document prints that as an amount
    text = unicodedata.normalize("NFKC", text)
    for m in _NUMBER.finditer(text):
        value = _parse_number(m.group())
        if value is not None and value == target and _looks_like_money(text, m):
            return True
    return False


_MONTHS = [
    ("january", "jan"),
    ("february", "feb"),
    ("march", "mar"),
    ("april", "apr"),
    ("may", "may"),
    ("june", "jun"),
    ("july", "jul"),
    ("august", "aug"),
    ("september", "sep", "sept"),
    ("october", "oct"),
    ("november", "nov"),
    ("december", "dec"),
]


@lru_cache(maxsize=512)
def _date_patterns(d: date) -> tuple[re.Pattern[str], re.Pattern[str]]:
    """(forms with the year, forms without it)."""
    # The lookaheads stop a shorter match inside a longer word or number: "nov" inside
    # "November 2026", "25" inside "25th, 2026". Without them the year-less forms below would
    # accept a date printed with a different year.
    day = rf"0?{d.day}(?:st|nd|rd|th)?(?![a-z])"
    month_num = rf"0?{d.month}"
    year = rf"(?:{d.year}|{d.year % 100:02d})"
    month_name = "(?:" + "|".join(_MONTHS[d.month - 1]) + r")(?![a-z])\.?"
    sep = r"\s*[/\-.]\s*"
    no_year_after = r"(?![\s\-,.]*\d)"
    forms = [
        rf"{d.year}{sep}{month_num}{sep}0?{d.day}",  # 2026-11-25
        rf"0?{d.day}{sep}{month_num}{sep}{year}",  # 25/11/2026, 25.11.26
        rf"{day}(?:\s+of)?[\s\-]*{month_name}[\s\-,]*{year}",  # 25 Nov 2026, 25-Nov-26
        rf"{month_name}\s*{day}[\s,]*{year}",  # November 25, 2026
    ]
    if d.day > 12:
        # US order only when it can't be a day/month swap: 11/25/2026 is unambiguous, while
        # 05/11/2026 would let a misread 11 May pass for 5 Nov.
        forms.append(rf"{month_num}{sep}0?{d.day}{sep}{year}")
    # No year printed ("debited on 25 Nov"): matches unless a year follows. Never for May:
    # "5 may apply" is not a date.
    yearless = []
    if d.month != 5:
        yearless = [
            rf"{day}(?:\s+of)?[\s\-]*{month_name}{no_year_after}",
            rf"{month_name}\s*{day}{no_year_after}",
        ]
    wrap = r"(?<![\d])(?:{})(?![\d])"
    full = re.compile(wrap.format("|".join(forms)), re.IGNORECASE)
    partial = re.compile(wrap.format("|".join(yearless) or "(?!)"), re.IGNORECASE)
    return full, partial


# A year as printed. Not a postcode after an Australian state ("Sydney NSW 2000").
_YEAR = re.compile(r"(?<!\d)(?<!NSW )(?<!ACT )(?<!VIC )(?<!QLD )(?:19|20)\d{2}(?!\d)")


def years_in(text: str) -> set[int]:
    return {int(y) for y in _YEAR.findall(unicodedata.normalize("NFKC", text))}


def date_in_text(d: date, text: str, *, document: str | None = None) -> bool:
    """The date as printed, with its year. A date printed without a year ("debited on 5 Nov")
    only counts when the document prints that year and no other: a bill issued in 2026 with
    "debited on 5 Nov" is 5 Nov 2026, but "25 Nov to 24 Dec 2025" on a 2026 bill could be
    either year, so it doesn't count. Without any year printed, the year is a guess.

    `document`: when `text` is a quote from a document, the document whose years decide."""
    text = unicodedata.normalize("NFKC", text)
    full, partial = _date_patterns(d)
    if full.search(text):
        return True
    if partial.search(text):
        return years_in(text if document is None else document) == {d.year}
    return False


def unsupported_fields(extraction: Extraction, text: str) -> list[str]:
    """The company, amount and date fields whose value isn't written in `text`.

    A scanned document has little or no text, so its values are usually reported here: it
    goes to review, which is the intended outcome until scans can be checked another way.
    """
    missing = []
    if extraction.vendor is not None and not vendor_in_text(extraction.vendor, text):
        missing.append("vendor")
    if extraction.amount is not None and not amount_in_text(extraction.amount, text):
        missing.append("amount")
    for field in ("issue_date", "due_date"):
        value = getattr(extraction, field)
        if value is not None and not date_in_text(value, text):
            missing.append(field)
    return missing


# ---- dates written in a document, to offer a person filling in a date ----------------------

_MONTH_OF = {name: i + 1 for i, names in enumerate(_MONTHS) for name in names}
_MON = "|".join(sorted(_MONTH_OF, key=len, reverse=True))
# Not inside a version or reference number ("v1.2.26", "12/01/2026/5", "Ref 2026-1-1-5"), but
# a range of two dates joined by a hyphen ("01/11/2025-30/11/2025") gives both.
_NOT_AFTER = r"(?<![\d])(?<![vV])(?<![vV][\d.])(?<![/\-.]\d)(?<![/.])"
# After the date: not "/5", ".3" or "-5" (more of a number), but "-30/11/2025" or "-31 Dec".
_NOT_BEFORE = rf"(?![\d])(?![/.]\d)(?!-\d{{1,2}}(?![\d/.\-]|\s*(?:{_MON})))"
_DATE_FORMS = re.compile(
    rf"{_NOT_AFTER}(?:"
    r"(?P<iy>\d{4})\s*(?P<s0>[/\-.])\s*(?P<im>\d{1,2})\s*(?P=s0)\s*(?P<id>\d{1,2})"  # 2026-01-12
    # 12/01/26, 12-01-2026; with dots only a four-digit year (1.2.26 is more often a version)
    r"|(?P<na>\d{1,2})\s*(?P<s1>[/\-])\s*(?P<nb>\d{1,2})\s*(?P=s1)\s*(?P<ny>\d{4}|\d{2})"
    r"|(?P<pa>\d{1,2})\.(?P<pb>\d{1,2})\.(?P<py>\d{4})"
    # 12 Jan 2026, 12-Jan-26, 5 Nov. Two digits after it are a year only if not a time or an
    # amount ("15 Jan 10:30", "5 Jan 12.50"); see _candidates for the rest.
    rf"|(?P<dd>\d{{1,2}})(?:st|nd|rd|th)?(?:\s+of)?[\s\-]*(?P<dm>{_MON})(?![a-z])\.?"
    r"(?:[\s\-,]*(?P<dy>\d{4}|\d{2})(?![:.]\d))?"
    rf"|(?P<mm>{_MON})(?![a-z])\.?\s*(?P<md>\d{{1,2}})(?:st|nd|rd|th)?(?:[\s,]*(?P<my>\d{{4}}))?"
    rf"){_NOT_BEFORE}",
    re.IGNORECASE,
)
MAX_DATES = 12


def _two_digit_year(yy: int, years: set[int]) -> int:
    """'98' is 1998 if the document prints 1998 (and not 2098), or if 2098 is far off."""
    late, early = 2000 + yy, 1900 + yy
    if early in years and late not in years:
        return early
    return late if late <= date.today().year + 10 else early


def _make(y: int | None, m: int, d: int) -> date | None:
    try:
        return date(y, m, d) if y is not None else None
    except ValueError:
        return None


def _candidates(m: re.Match[str], years: set[int]) -> tuple[date | None, str]:
    """What one printed date means, and how it's printed. A numeric date reads day first (as
    in Australia), month first only when the day can't be the month: 05/11/2026 is 5 Nov,
    11/25/2026 is 25 Nov. A date printed without a year takes the document's only year."""
    g = m.groupdict()
    printed = m.group().strip()
    only_year = next(iter(years)) if len(years) == 1 else None

    def year(text: str) -> int:
        return _two_digit_year(int(text), years) if len(text) == 2 else int(text)

    if g["iy"]:
        return _make(int(g["iy"]), int(g["im"]), int(g["id"])), printed
    if g["na"] or g["pa"]:
        a, b, y = (int(g["na"]), int(g["nb"]), year(g["ny"])) if g["na"] else (
            int(g["pa"]), int(g["pb"]), int(g["py"]))  # fmt: skip
        return (_make(y, b, a) if b <= 12 else _make(y, a, b)), printed
    if g["dd"]:
        y: int | None = only_year
        if g["dy"] and (len(g["dy"]) == 4 or year(g["dy"]) in years):
            y = year(g["dy"])
        elif g["dy"]:
            # Two digits that aren't a year the document prints: a count, not the year
            # ("5 Jan, 45 items"). Read it as printed without a year.
            printed = m.group()[: m.start("dy") - m.start()].rstrip(" ,-").strip()
        return _make(y, _MONTH_OF[g["dm"].lower()], int(g["dd"])), printed
    y = int(g["my"]) if g["my"] else only_year
    return _make(y, _MONTH_OF[g["mm"].lower()], int(g["md"])), printed


def dates_in(text: str) -> list[dict[str, str]]:
    """The dates written in a document, in the order they first appear: each as printed, as
    an ISO date, and the line around it ("Booked on 12/01/26"). Only dates that the source
    check accepts (date_in_text), so a person who picks one can save it without a warning."""
    text = unicodedata.normalize("NFKC", text)
    years = years_in(text)
    checked: set[date] = set()  # accepted or not: each date is checked once
    out = []
    for m in _DATE_FORMS.finditer(text):
        d, printed = _candidates(m, years)
        if d is None or d in checked:
            continue
        checked.add(d)
        if not 1900 <= d.year <= date.today().year + 10 or not date_in_text(d, text):
            continue
        start = text.rfind("\n", 0, m.start()) + 1
        end = text.find("\n", m.end())
        raw = text[start : end if end != -1 else len(text)]
        lead = len(raw) - len(raw.lstrip())
        line, at = raw.strip(), m.start() - start - lead
        if len(line) > 80:  # the words nearest the date
            line = "…" + line[max(0, at - 35) : at + len(m.group()) + 35].strip() + "…"
        out.append({"printed": printed, "iso": d.isoformat(), "context": line})
        if len(out) == MAX_DATES:
            break
    return out
