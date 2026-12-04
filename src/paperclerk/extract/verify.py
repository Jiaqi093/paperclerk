"""F2 step 3: is the answer backed by the document? Two checks, run on the document's own text
(never on the file name, never on the markup sent to the model):

1. Source check: each company, amount and date the model gave is written in the document.
2. Evidence check: for each of them the model quoted the document, the quote really is in the
   document, and the quote shows that value. Spaces and punctuation in the quote don't count,
   except inside numbers; against text recognised on a scan, letters may differ a little, numbers
   never (see _quote_in).

Neither check changes the answer. Each problem is a reason to send the document to review.

A value read from a scanned page has no text to be found in. Such problems are marked
`scanned`: they can't be settled by asking another model, only by a person (or, later, by
text recognised on the device).
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from paperclerk.extract.schemas import Extraction
from paperclerk.extract.source_check import (
    LITERAL_FIELDS,
    amount_in_text,
    date_in_text,
    normalize_vendor,
    vendor_in_text,
)

_LABELS = {
    "vendor": "company",
    "amount": "amount",
    "issue_date": "issue date",
    "due_date": "due date",
}


@dataclass(frozen=True)
class Problem:
    field: str  # one of LITERAL_FIELDS
    what: str  # "not in the document", "no quote", "quote not in the document", ...
    scanned: bool = False  # the document has scanned pages, so this can't be checked in text
    ocr: bool = False  # checked against text recognised on the scanned pages

    def __str__(self) -> str:
        label = _LABELS.get(self.field, self.field)
        if self.scanned and self.ocr:
            tail = " (not in the text recognised on the scanned pages either)"
        elif self.scanned:
            tail = " (may be on a scanned page, which can't be checked)"
        else:
            tail = ""
        return f"{label}: {self.what}{tail}"


def check(
    extraction: Extraction, text: str, *, has_scanned_pages: bool = False, ocr: bool = False
) -> list[Problem]:
    """Problems with the company, amount and dates in `extraction`, against the document's
    text. Empty: every value given is written in the document and quoted from it."""
    problems: list[Problem] = []
    flat_text = _flat(text)
    evidence = extraction.evidence
    for field in LITERAL_FIELDS:
        value = getattr(extraction, field)
        if value is None:
            continue
        if not _shows(field, value, text):
            problems.append(Problem(field, "not in the document", has_scanned_pages, ocr))
            continue  # the quote can't fix that; one reason per field is enough
        quote = getattr(evidence, field, None) if evidence is not None else None
        if not quote or not quote.strip():
            problems.append(Problem(field, "no quote from the document"))
        elif not _quote_in(quote, flat_text, letters_may_differ=ocr):
            problems.append(Problem(field, "quote not in the document", has_scanned_pages, ocr))
        elif not _shows(field, value, quote, document=text):
            problems.append(Problem(field, "quote doesn't show this value"))
    return problems


def can_retry(problems: list[Problem]) -> bool:
    """Worth asking a stronger model: some problem is in text a model can be checked against."""
    return any(not p.scanned for p in problems)


# How bad a problem is, for choosing between two answers: a value that isn't in the document
# may be made up; a missing or loose quote is a sloppier answer, not a wrong value.
_WEIGHT = {"not in the document": 3}
DROPPED_WEIGHT = 3  # a value one answer gave and the other left out


def badness(problems: list[Problem]) -> int:
    return sum(_WEIGHT.get(p.what, 1) for p in problems)


_NUMBERS = re.compile(r"-?\d+(?:[^\w\s]+\d+|(?: \d+))*")
_MONTHS = frozenset(
    "jan feb mar apr may jun jul aug sep sept oct nov dec january february march april june "
    "july august september october november december".split()
)


def _quote_in(quote: str, flat_text: str, *, letters_may_differ: bool = False) -> bool:
    """The quote is in the document, as whole words and numbers: "5 Aug 2026" isn't found in
    "15 Aug 2026", nor "36.46" in "236.46", nor "$50.00" in "-$50.00".

    Spaces and punctuation don't count ("Net Total: RM 23.80" is "NetTotal RM23.80"), except in
    a number: "23.80" isn't "2,380", "01/08" isn't "01-08", "2 23.80" isn't "22 3.80", and a
    minus sign or bracket before a number ("-$50.00", "($50.00)": a credit) is kept.

    `letters_may_differ` (checking against text recognised on a scan, which misreads letters):
    in the recognised text, after ocr.SEPARATOR, the quote also counts as found with one letter
    misread, left out or added ("GSl" for "GST"), as long as every number and month name is the
    same: "Incl" isn't "Excl", nor "Jun" "Jul". Never in the document's own text."""
    from paperclerk.ingest.ocr import SEPARATOR

    flat_quote = _flat(quote)
    q, _ = _compact(flat_quote)
    if not q:
        return False
    for i, segment in enumerate(flat_text.split(SEPARATOR.strip())):
        t, at = _compact(segment)
        if _found(q, t, at, segment):
            return True
        if letters_may_differ and i > 0 and _found_alike(q, _months(flat_quote), t, at, segment):
            return True
    return False


def _compact(flat: str) -> tuple[str, list[int]]:
    """`flat` with spaces and punctuation left out, except: punctuation between two digits (a
    space only, kept as one space), and a minus sign or opening bracket before a number, kept as
    "-". For each character kept, its position in `flat`."""
    out: list[str] = []
    at: list[int] = []
    i, n = 0, len(flat)
    while i < n:
        if flat[i].isalnum():
            out.append(flat[i])
            at.append(i)
            i += 1
            continue
        j = i
        while j < n and not flat[j].isalnum():
            j += 1
        digit_after = j < n and flat[j].isdigit()
        run = flat[i:j]
        if digit_after and i > 0 and flat[i - 1].isdigit():  # inside a number
            # "1,200.00", "01/08": kept as written. A gap ("2 23.80", "2026 - 30/09") is a space.
            gap = run[0].isspace() and run[-1].isspace()
            marks = [] if gap else [(k, flat[k]) for k in range(i, j) if not flat[k].isspace()]
            for k, ch in marks or [(i, " ")]:
                out.append(ch)
                at.append(k)
        elif digit_after:
            sign = _sign(flat, i, j)
            if sign is not None:
                out.append("-")
                at.append(sign)
        i = j
    return "".join(out), at


_SIGN_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")


def _sign(flat: str, i: int, j: int) -> int | None:
    """Where the minus sign is in flat[i:j], the run before the number at j: "-50.00",
    "-$50.00", "($50.00)", "Balance-$50.00". Only a currency sign may come between it and the
    number, and a bracket counts only when one closes right after the number ("(15 Aug 2026)"
    isn't a credit, nor "Amount due - $23.80")."""
    k = j - 1
    while k >= i and flat[k] in "$€£¥":
        k -= 1
    if k < i:
        return None
    if flat[k] in "-−":
        return k
    if flat[k] == "(":
        end = _SIGN_NUMBER.match(flat, j).end()
        return k if end < len(flat) and flat[end] == ")" else None
    return None


def _edges_ok(flat: str, start: int, end: int) -> bool:
    """flat[start:end] starts and ends a word or number: no letter or digit just outside it, and
    no number it was cut from ("200.00" out of "1,200.00")."""
    if start > 0 and flat[start - 1].isalnum():
        return False
    if end < len(flat) and flat[end].isalnum():
        return False
    cut_before = start > 1 and flat[start - 1] in ".," and flat[start - 2].isdigit()
    cut_after = end + 1 < len(flat) and flat[end] in ".," and flat[end + 1].isdigit()
    return not (flat[start].isdigit() and cut_before or flat[end - 1].isdigit() and cut_after)


def _whole(q: str, t: str, at: list[int], flat: str, k: int, size: int) -> bool:
    """t[k:k+size] is a whole run of words and numbers, without a sign cut off its start."""
    if k > 0 and t[k - 1] == "-" and q[0] != "-":
        return False
    return _edges_ok(flat, at[k], at[k + size - 1] + 1)


def _found(q: str, t: str, at: list[int], flat: str) -> bool:
    k = t.find(q)
    while k != -1:
        if _whole(q, t, at, flat, k, len(q)):
            return True
        k = t.find(q, k + 1)
    return False


def _found_alike(q: str, months: list[str], t: str, at: list[int], flat: str) -> bool:
    """q in t with one letter different, misread, left out or added. Either half of q is in
    t exactly, so only the places where one is are tried."""
    if len(q) < 4:
        return False
    half = len(q) // 2
    starts: set[int] = set()
    for part, offset in ((q[:half], 0), (q[half:], half)):
        k = t.find(part)
        while k != -1:
            starts.update(k - offset + d for d in (-1, 0, 1))
            k = t.find(part, k + 1)
    numbers = _NUMBERS.findall(q)
    for k in sorted(starts):
        for size in (len(q), len(q) - 1, len(q) + 1):
            if k < 0 or k + size > len(t):
                continue
            window = t[k : k + size]
            if (
                _one_letter_apart(q, window)
                and _NUMBERS.findall(window) == numbers
                and _months(flat[at[k] : at[k + size - 1] + 1]) == months
                and _whole(q, t, at, flat, k, size)
            ):
                return True
    return False


def _one_letter_apart(a: str, b: str) -> bool:
    """a and b differ by exactly one letter changed, left out or added."""
    if a == b or abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        diff = [(x, y) for x, y in zip(a, b, strict=True) if x != y]
        return len(diff) == 1 and diff[0][0].isalpha() and diff[0][1].isalpha()
    short, long = (a, b) if len(a) < len(b) else (b, a)
    for i, ch in enumerate(long):
        if long[:i] + long[i + 1 :] == short:
            return ch.isalpha()
    return False


def _months(flat: str) -> list[str]:
    """The month names among the words of `flat`, in order."""
    return [w for w in re.findall(r"[^\W\d_]+", flat) if w in _MONTHS]


def _shows(field: str, value, text: str, *, document: str | None = None) -> bool:
    if field == "vendor":
        return vendor_in_text(value, text)
    if field == "amount":
        return amount_in_text(value, text)
    return date_in_text(value, text, document=document)


def same_value(field: str, a, b) -> bool:
    """Two answers agree on a field. Company names agree without legal suffixes, and when one
    is the other written shorter ("Origin" and "Origin Energy"): the same brand."""
    if field == "vendor":
        x, y = normalize_vendor(a), normalize_vendor(b)
        return f" {x} " in f" {y} " or f" {y} " in f" {x} "
    if field == "amount":
        return abs(a - b) < 0.005
    return a == b


_TYPOGRAPHY = str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"', "–": "-", "—": "-"})


def _flat(text: str) -> str:
    """For comparing a quote with the document: PDF text breaks lines and spaces oddly and a
    model tidies them when it copies, so case, spacing, line breaks, curly quotes and dashes
    don't count, nor a space between a currency sign and its number ("$ 264.37"). The words
    and figures must be the same."""
    text = unicodedata.normalize("NFKC", text).casefold().translate(_TYPOGRAPHY)
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Cf")  # soft hyphens etc.
    text = re.sub(r"\s+", " ", text).strip()
    return re.sub(r"([$€£¥])\s+(?=\d)", r"\1", text)
