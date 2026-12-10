"""F2 step 3: source and evidence check, scans to the vision model, and the second read."""

from __future__ import annotations

from datetime import date

import pytest

from paperclerk.extract.classifier import extract
from paperclerk.extract.schemas import DocType, Evidence, Extraction, ModelAnswer
from paperclerk.extract.verify import Problem, _flat, _quote_in, can_retry, check
from paperclerk.ingest.parsers import Page
from paperclerk.ingest.parsers.base import ParsedDocument
from paperclerk.llm.base import LLMError, LLMResult, Usage

TEXT = "ORIGIN ENERGY\nThis period $214.37\nAmount due\n$236.46\nNew charges due 05 Aug 2026"
QUOTES = {"vendor": "Origin Energy", "amount": "Amount due $236.46",
          "issue_date": None, "due_date": "New charges due 05 Aug 2026"}  # fmt: skip


def _ex(evidence=QUOTES, **kw) -> Extraction:
    values = dict(vendor="Origin Energy", amount=236.46, due_date=date(2026, 8, 5))
    values.update(kw)
    ev = Evidence(**evidence) if evidence is not None else None
    return Extraction(doc_type=DocType.INVOICE, confidence=0.9, evidence=ev, **values)


def test_answer_quoted_from_the_document_passes():
    # the quote spans a line break in the PDF text and differs in case: still the same words
    assert check(_ex(), TEXT) == []


def test_value_not_in_the_document():
    assert check(_ex(amount=246.37), TEXT) == [Problem("amount", "not in the document")]


def test_missing_made_up_and_mismatched_quotes():
    assert check(_ex(evidence=None), TEXT) == [
        Problem("vendor", "no quote from the document"),
        Problem("amount", "no quote from the document"),
        Problem("due_date", "no quote from the document"),
    ]
    made_up = {**QUOTES, "amount": "Total payable $236.46"}
    assert check(_ex(evidence=made_up), TEXT) == [Problem("amount", "quote not in the document")]
    wrong_line = {**QUOTES, "amount": "This period $214.37"}  # real line, other value
    assert check(_ex(evidence=wrong_line), TEXT) == [
        Problem("amount", "quote doesn't show this value")
    ]


def test_null_fields_need_no_quote():
    assert check(_ex(evidence={}, vendor=None, amount=None, due_date=None), TEXT) == []


def test_file_name_is_never_a_source():
    # the date is only in the file name, which the check never sees
    problems = check(_ex(issue_date=date(2026, 7, 15)), TEXT)
    assert problems == [Problem("issue_date", "not in the document")]


def test_scanned_problems_are_marked_and_not_worth_a_second_read():
    problems = check(_ex(), "", has_scanned_pages=True)
    assert all(p.scanned for p in problems) and not can_retry(problems)
    assert str(problems[1]) == (
        "amount: not in the document (may be on a scanned page, which can't be checked)"
    )
    assert can_retry([Problem("amount", "quote not in the document")])


# --- the flow ------------------------------------------------------------------------------

DOC = ParsedDocument("application/pdf", (Page(TEXT),))
SCAN = ParsedDocument("image/jpeg", (Page("", needs_vision=True),))


def _answer(amount: float, amount_quote: str | None = "Amount due $236.46") -> ModelAnswer:
    return ModelAnswer(
        doc_type=DocType.INVOICE, reasoning="bill", vendor="Origin Energy", amount=amount,
        currency="AUD", issue_date=None, due_date=date(2026, 8, 5), is_recurring=True,
        period="monthly", confidence=0.9,
        evidence={**QUOTES, "amount": amount_quote},
    )  # fmt: skip


def _run(doc, data, answers: dict[str, list], model="claude-sonnet-5-5", vision=None):
    log: list[str] = []

    def client_for(name):
        class Client:
            def structured(self, **kw):
                log.append(name)
                outcome = answers[name].pop(0)
                if isinstance(outcome, str):
                    raise LLMError(outcome, "boom", model=name, usage=Usage(1, 1), cost_usd=0.1)
                return LLMResult(outcome, name, Usage(10, 10), 5, 0.01)

        return Client()

    result = extract(doc, data, "b.pdf", model=model, client_for=client_for, vision_model=vision)
    return result, log


def test_clean_answer_needs_no_second_read():
    result, log = _run(DOC, b"", {"claude-sonnet-5-5": [_answer(236.46)]})
    assert log == ["claude-sonnet-5-5"] and result.problems == () and not result.fell_back


def test_failed_check_gets_one_read_by_the_stronger_model():
    result, log = _run(
        DOC, b"",
        {"claude-sonnet-5-5": [_answer(246.37)], "claude-opus-5-5": [_answer(236.46)]},
    )  # fmt: skip
    assert log == ["claude-sonnet-5-5", "claude-opus-5-5"]
    assert result.extraction.amount == 236.46 and result.problems == ()
    assert result.fell_back and result.model == "claude-opus-5-5"
    assert result.attempts[-1].second_read and result.cost_usd == 0.02


def test_second_read_kept_only_if_not_worse():
    worse = _answer(999.99, amount_quote="Total 999.99")
    worse = worse.model_copy(update={"vendor": "AGL"})
    result, _ = _run(DOC, b"", {"claude-sonnet-5-5": [_answer(246.37)], "claude-opus-5-5": [worse]})
    assert result.extraction.amount == 246.37 and not result.fell_back
    assert [str(p) for p in result.problems] == [
        "amount: not in the document",
        "company: the two reads disagree",  # the first read's company was in the document
    ]


def test_second_read_that_errors_keeps_the_first_answer():
    result, log = _run(
        DOC, b"", {"claude-sonnet-5-5": [_answer(246.37)], "claude-opus-5-5": ["api"]}
    )
    assert log == ["claude-sonnet-5-5", "claude-opus-5-5"]
    assert result.extraction.amount == 246.37 and len(result.problems) == 1


def test_strongest_model_has_no_second_read():
    result, log = _run(DOC, b"", {"claude-opus-5-5": [_answer(246.37)]}, model="claude-opus-5-5")
    assert log == ["claude-opus-5-5"] and len(result.problems) == 1


def test_scan_goes_to_the_vision_model_and_is_not_reread(tmp_path):
    from PIL import Image

    Image.new("RGB", (40, 60), "white").save(tmp_path / "s.jpg")
    data = (tmp_path / "s.jpg").read_bytes()
    result, log = _run(SCAN, data, {"claude-opus-5-5": [_answer(236.46)]}, vision="claude-opus-5-5")
    assert log == ["claude-opus-5-5"] and result.requested_model == "claude-opus-5-5"
    assert result.problems and all(p.scanned for p in result.problems)


def test_scan_without_a_vision_model_uses_the_main_one(tmp_path):
    from PIL import Image

    Image.new("RGB", (40, 60), "white").save(tmp_path / "s.jpg")
    data = (tmp_path / "s.jpg").read_bytes()
    result, log = _run(SCAN, data, {"claude-sonnet-5-5": [_answer(236.46)]})
    assert log == ["claude-sonnet-5-5"]  # scanned problems: no second read either


# --- review round 1 ---------------------------------------------------------------------


def test_quote_must_match_whole_words_and_numbers():
    text = "Invoice date 05/08/2026\nDue 15 Aug 2026\nTotal $236.46"
    ex = _ex(amount=None, vendor=None, due_date=date(2026, 8, 5),
             evidence={"vendor": None, "amount": None, "issue_date": None,
                       "due_date": "5 Aug 2026"})  # fmt: skip
    assert check(ex, text) == [Problem("due_date", "quote not in the document")]
    ex = _ex(vendor=None, due_date=None, amount=36.46, evidence={**QUOTES, "amount": "36.46"})
    assert check(ex, "Total $236.46 and fee $36.46") == []  # a real "$36.46" is there
    assert check(ex, "Total $236.46, fee 36.46 AUD") == []
    only_inside = check(ex, "Total $236.46")  # 36.46 only as part of 236.46
    assert only_inside == [Problem("amount", "not in the document")]


def test_tidied_quote_still_matches():
    text = "McDonald\u2019s Pty Ltd\nTotal due $ 264.37\nPeriod 1\u20133 Nov"
    ex = Extraction(
        doc_type=DocType.RECEIPT, vendor="McDonald's", amount=264.37, confidence=0.9,
        evidence=Evidence(vendor="McDonald's Pty Ltd", amount="Total due $264.37"),
    )  # fmt: skip
    assert check(ex, text) == []


def test_empty_second_read_does_not_win():
    empty = _answer(236.46).model_copy(update={"vendor": None, "amount": None, "due_date": None})
    result, log = _run(
        DOC, b"", {"claude-sonnet-5-5": [_answer(246.37)], "claude-opus-5-5": [empty]}
    )
    assert log == ["claude-sonnet-5-5", "claude-opus-5-5"]
    assert result.extraction.amount == 246.37 and not result.fell_back  # first read kept


def test_a_made_up_value_outweighs_a_missing_quote():
    no_quote = _answer(236.46, amount_quote=None)  # right value, no quote: 1 point
    made_up = _answer(246.37)  # value not in the document: 3 points
    result, _ = _run(DOC, b"", {"claude-sonnet-5-5": [no_quote], "claude-opus-5-5": [made_up]})
    assert result.extraction.amount == 236.46
    assert [str(p) for p in result.problems] == [
        "amount: no quote from the document",
        "amount: the two reads disagree",
    ]


def test_mixed_document_still_gets_a_second_read():
    mixed = ParsedDocument("application/pdf", (Page(TEXT), Page("", needs_vision=True)))
    log: list[str] = []
    answers = {"claude-sonnet-5-5": [_answer(246.37)], "claude-opus-5-5": [_answer(236.46)]}

    def client_for(name):
        class Client:
            def structured(self, **kw):
                log.append(name)
                return LLMResult(answers[name].pop(0), name, Usage(10, 10), 5, 0.01)

        return Client()

    from paperclerk.extract.classifier import extract_input
    from paperclerk.extract.inputs import ModelInput

    result = extract_input(
        ModelInput("doc", ()), mixed.text, has_scanned_pages=True,
        model="claude-sonnet-5-5", client_for=client_for,
    )  # fmt: skip
    assert log == ["claude-sonnet-5-5", "claude-opus-5-5"] and result.problems == ()


# --- review round 2 ---------------------------------------------------------------------


def test_second_read_cannot_swap_a_found_value_for_another_without_review():
    sloppy = _answer(236.46, amount_quote="Amount owing $236.46")  # right, quote not verbatim
    other = _answer(214.37, amount_quote="This period $214.37")  # wrong, but clean
    result, _ = _run(DOC, b"", {"claude-sonnet-5-5": [sloppy], "claude-opus-5-5": [other]})
    assert result.extraction.amount == 214.37
    assert [str(p) for p in result.problems] == ["amount: the two reads disagree"]  # reviewed


def test_second_read_leaving_values_out_is_a_reason_for_review():
    bad = _answer(246.37).model_copy(update={"vendor": "AGL"})  # 2 values not in the document
    empty = _answer(236.46).model_copy(update={"vendor": None, "amount": None, "due_date": None})
    result, _ = _run(DOC, b"", {"claude-sonnet-5-5": [bad], "claude-opus-5-5": [empty]})
    assert "due date: the second read left this out" in [str(p) for p in result.problems]


def test_yearless_quote_is_checked_against_the_documents_year():
    text = "Statement 2026\nWill be debited on 5 Nov"
    ex = _ex(vendor=None, amount=None, due_date=date(2026, 11, 5),
             evidence={"vendor": None, "amount": None, "issue_date": None,
                       "due_date": "debited on 5 Nov"})  # fmt: skip
    assert check(ex, text) == []


def test_quotes_with_punctuation_at_the_edges():
    text = "Total(incl. GST)AUD$264.37 Due 24 Oct 2026.Pay now"
    ex = Extraction(
        doc_type=DocType.INVOICE, amount=264.37, due_date=date(2026, 10, 24), confidence=0.9,
        evidence=Evidence(amount="$264.37", due_date="Due 24 Oct 2026."),
    )  # fmt: skip
    assert check(ex, text) == []


def test_number_cannot_be_cut_at_a_separator():
    text = "Total $1,200.00\nDeposit paid"
    ex = Extraction(
        doc_type=DocType.INVOICE, amount=1200.0, confidence=0.9,
        evidence=Evidence(amount="$1,200"),
    )  # fmt: skip
    assert check(ex, text) == [Problem("amount", "quote not in the document")]


def test_all_scanned_with_a_little_text_gets_no_second_read(tmp_path):
    from PIL import Image

    Image.new("RGB", (40, 60), "white").save(tmp_path / "s.jpg")
    scan = ParsedDocument("image/jpeg", (Page("Scanned by CamScanner", needs_vision=True),))
    result, log = _run(
        scan, (tmp_path / "s.jpg").read_bytes(),
        {"claude-sonnet-5-5": [_answer(236.46)]},
    )  # fmt: skip
    assert log == ["claude-sonnet-5-5"] and result.problems


def test_shorter_brand_name_is_the_same_company():
    from paperclerk.extract.verify import same_value

    assert same_value("vendor", "Origin", "Origin Energy Pty Ltd")
    assert not same_value("vendor", "Origin Energy", "AGL Energy")


# --- spaces, punctuation, and letters misread on scans ------------------------------------


@pytest.mark.parametrize(
    "quote, text",
    [
        ("Net Total: RM 23.80", "NET TOTAL RM23.80"),
        ("Total Incl. GST", "Total Incl GST:"),
        ("Sub-Total 9.00", "Sub Total 9.00"),
        ("$264.37", "AUD$264.37"),
        ("2 23.80", "Qty 2 23.80"),
        ("23. 80", "23.80"),
        ("Balance -$50.00", "Balance ($50.00)"),  # either way, a credit
        ("$23.80", "Amount due – $23.80"),  # a dash, not a minus sign
        ("30/09/2026", "Period 01/07/2026 - 30/09/2026"),
        ("30 Sep 2026", "Period 1 Jul - 30 Sep 2026"),
        ("15 Aug 2026", "Due date (15 Aug 2026)"),  # brackets, not a credit
    ],
)
def test_spaces_and_punctuation_dont_count(quote, text):
    assert _quote_in(quote, _flat(text))


@pytest.mark.parametrize(
    "quote, text",
    [
        ("23.80", "Total 2,380"),  # the decimal point is part of the number
        ("2 23.80", "22 3.80"),  # so is a space between digits
        ("200.00", "1,200.00"),  # not cut out of a longer number
        ("5 Aug 2026", "15 Aug 2026"),
        ("Total 9.00", "Subtotal 9.00"),  # not cut out of a longer word
        ("23.8", "23.80"),
        ("Total RM23.80", "NetTotal RM23.80"),
        ("Account balance $50.00", "Account balance -$50.00 (in credit)"),  # a credit
        ("Account balance $50.00", "Account balance ($50.00)"),
        ("$50.00", "-$50.00"),
        ("Balance $50.00", "Balance-$50.00"),
        ("Credit 50.00", "Credit-50.00"),
        ("Due 01/08/2026", "Due 01-08-2026"),
    ],
)
def test_still_whole_words_and_numbers(quote, text):
    assert not _quote_in(quote, _flat(text))
    assert not _quote_in(quote, _flat(_scanned(text)), letters_may_differ=True)


def _scanned(text: str) -> str:
    """`text` as recognised on a scanned page."""
    from paperclerk.ingest.ocr import check_text

    return check_text([Page("", True, text)])


@pytest.mark.parametrize(
    "quote, text",
    [
        ("Total Incl. GST RM 23.80", "Total Incl. GSl RM 23.80"),  # a letter misread
        ("Rounding Adj 0.00", "Rounding Ad) 0.00"),
        ("Total Incl GST 23.80", "Total Inc GST 23.80"),  # a letter dropped
    ],
)
def test_on_scans_letters_may_differ_a_little(quote, text):
    assert not _quote_in(quote, _flat(_scanned(text)))
    assert _quote_in(quote, _flat(_scanned(text)), letters_may_differ=True)


@pytest.mark.parametrize(
    "quote, text",
    [
        ("Total RM 23.80", "Total RM 28.80"),  # numbers never differ
        ("Total RM 23.80", "Total RM 23.8O"),  # not even a digit read as a letter
        ("SALON DU CHOCOLAT", "SAL0N DU CHOCOLAT"),  # nor a letter read as a digit
        ("Total 9.00", "Subtotal 9.00"),
        ("Cash 50.00", "Change 50.00"),  # different words
        ("Net Total 23.80", "Net Total 1 23.80"),
        ("Issue date 5 Jun 2026", "Issue date 5 Jul 2026"),  # a month is never misread
        ("Invoice date 3 May 2026", "Invoice date 3 Mar 2026"),
        ("Due date Jun 5 2026", "Due dateJul 5 2026"),
        ("Total Incl GST $100.00", "Total Excl GST $100.00"),  # two letters: another word
        ("Account balance $50.00", "Account balance -$50.00"),
        ("Total 9.00", "Totals 9.000"),
    ],
)
def test_on_scans_numbers_and_words_still_must_match(quote, text):
    assert not _quote_in(quote, _flat(_scanned(text)), letters_may_differ=True)


def test_letters_may_differ_only_in_text_recognised_on_a_scan():
    from paperclerk.ingest.ocr import check_text

    ex = _ex(evidence={**QUOTES, "amount": "Amount dve $236.46"})
    scanned = check_text([Page(""), Page("", True, TEXT)])
    assert check(ex, scanned, has_scanned_pages=True, ocr=True) == []
    # the switch off, or the document's own text: letters must match
    assert [p.what for p in check(ex, scanned, has_scanned_pages=True)] == [
        "quote not in the document"
    ]
    assert [p.what for p in check(ex, TEXT, ocr=True)] == ["quote not in the document"]


def test_a_misread_quote_still_needs_the_value_itself_in_the_document():
    from paperclerk.ingest.ocr import check_text

    ex = _ex(amount=236.47, evidence={**QUOTES, "amount": "Amount dve $236.47"})
    scanned = check_text([Page("", True, TEXT)])
    assert [p.what for p in check(ex, scanned, has_scanned_pages=True, ocr=True)] == [
        "not in the document"
    ]


def test_letter_tolerance_stays_fast_on_long_scans():
    import time

    text = _flat(_scanned("lorem ipsum dolor sit amet " * 2500))
    start = time.perf_counter()
    assert not _quote_in("Salon du Chocolat Sdn Bhd " * 4, text, letters_may_differ=True)
    assert time.perf_counter() - start < 1


# --- dates written in a document, offered when a person fills in a date --------------------


def test_dates_in_a_document_as_printed_with_their_line():
    from paperclerk.extract.source_check import dates_in

    text = (
        "Murrays Coaches\nBooked on 12/01/26\nTravel date: 15 Jan 2026, return Jan 20\n"
        "Invoice 2026-01-11 due 11/25/2026\nSydney NSW 2000  Ref 1.2.3\n"
        "5 may apply 31/02/2026 total 12.50\nBooked on 12/01/26"
    )
    found = dates_in(text)
    assert [(d["printed"], d["iso"]) for d in found] == [
        ("12/01/26", "2026-01-12"),  # day first, as in Australia
        ("15 Jan 2026", "2026-01-15"),
        ("Jan 20", "2026-01-20"),  # no year printed: the document's only year
        ("2026-01-11", "2026-01-11"),
        ("11/25/2026", "2026-11-25"),  # month first only when it can't be the day
    ]  # not 31 Feb, "5 may", a postcode, a version or an amount; each date once
    assert found[0]["context"] == "Booked on 12/01/26"


def test_a_date_without_a_year_is_left_out_when_the_document_has_several_years():
    from paperclerk.extract.source_check import dates_in

    assert [d["iso"] for d in dates_in("25 Nov to 24 Dec 2025\nIssued 3 Jan 2026")] == [
        "2025-12-24", "2026-01-03",
    ]  # fmt: skip


def test_every_date_offered_passes_the_source_check():
    from paperclerk.extract.source_check import date_in_text, dates_in

    text = "Paid 05.11.25, next 5/11/2025; due Nov 5th, 2025 and 2025-11-05\n" * 3
    found = dates_in(text)
    assert [d["iso"] for d in found] == ["2025-11-05"]
    assert all(date_in_text(date.fromisoformat(d["iso"]), text) for d in found)


@pytest.mark.parametrize(
    "text",
    [
        "Booked Wed 15 Jan 10:30am, 2026",  # a time, not the year 2010
        "Paid 5 Jan 12.50 in 2026",  # an amount
        "Paid 5 Jan, 45 items, 2026",  # a count
        "Version 1.2.26 v3.12.24 Total 12.01.26 in 2026",  # versions, dotted short dates
        "invoice no 12/01/2026/5",  # inside a reference
        "Ref 2026-1-1-5",
        "Firmware v2.1.2026",
    ],
)
def test_no_date_is_made_of_a_time_an_amount_or_a_reference(text):
    from paperclerk.extract.source_check import dates_in

    assert dates_in(text) == []


def test_two_digit_years_follow_the_document():
    from paperclerk.extract.source_check import dates_in

    assert dates_in("Invoice date 12/01/98")[0]["iso"] == "1998-01-12"  # not 2098
    assert dates_in("Booked on 12/01/26")[0]["iso"] == "2026-01-12"
    assert dates_in("5 Jan 26, receipt for 2026")[0]["iso"] == "2026-01-05"


def test_date_context_is_the_words_around_it():
    from paperclerk.extract.source_check import dates_in

    found = dates_in(" " * 60 + "Due 5 Jan 2026 " + "x" * 100)
    assert found[0]["context"].startswith("…Due 5 Jan 2026")
    assert dates_in("") == []


def test_dates_on_scanned_pages_are_offered_without_the_ocr_mark():
    from paperclerk.extract.source_check import dates_in
    from paperclerk.ingest.ocr import SEPARATOR, check_text
    from paperclerk.ingest.parsers.base import Page

    pages = [Page(text="", needs_vision=True, ocr_text="TAX INVOICE\nDate: 03/02/2026")]
    found = dates_in(check_text(pages))
    assert [(d["iso"], d["context"]) for d in found] == [("2026-02-03", "Date: 03/02/2026")]
    assert SEPARATOR.strip() not in found[0]["context"]


def test_at_most_a_dozen_dates_and_quick_on_long_text():
    import time

    from paperclerk.extract.source_check import MAX_DATES, dates_in

    many = "\n".join(f"Paid {d} Mar 2026" for d in range(1, 29))
    assert len(dates_in(many)) == MAX_DATES
    start = time.monotonic()
    dates_in("due 30 May x " * 5000 + "2026")  # the same rejected date over and over
    assert time.monotonic() - start < 1


@pytest.mark.parametrize(
    ("text", "dates"),
    [
        ("Period 01/11/2025-30/11/2025", ["2025-11-01", "2025-11-30"]),
        ("01.11.2025-30.11.2025", ["2025-11-01", "2025-11-30"]),
        ("From 1 Dec 2025-31 Dec 2025", ["2025-12-01", "2025-12-31"]),
    ],
)
def test_both_dates_of_a_range_joined_by_a_hyphen(text, dates):
    from paperclerk.extract.source_check import dates_in

    assert [d["iso"] for d in dates_in(text)] == dates
