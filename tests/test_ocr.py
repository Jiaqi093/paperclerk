"""On-device OCR: stored per scanned page, never sent to the model, used by the checks only
when llm.check_scans_with_ocr is on. A fake recogniser here; the real one on macOS at the end."""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

import pytest
from PIL import Image

from paperclerk.config import LLMSettings, Settings
from paperclerk.core import PaperClerk
from paperclerk.db import connect, repo
from paperclerk.extract import cache
from paperclerk.extract.schemas import DocType, ModelAnswer
from paperclerk.ingest import ocr
from paperclerk.ingest.parsers import Page
from paperclerk.llm.base import LLMResult, Usage

_REAL_AVAILABLE = ocr.available  # before the autouse fixture in conftest replaces it

RECEIPT = "SALON DU CHOCOLAT\nNET TOTAL: RM 23.80\n19/02/2018"


@pytest.fixture
def fake_ocr(monkeypatch):
    monkeypatch.setattr(ocr, "available", lambda: True)
    monkeypatch.setattr(ocr, "recognize", lambda image: RECEIPT)


@pytest.fixture
def folder(tmp_path):
    root = tmp_path / "inbox"
    root.mkdir()
    Image.new("RGB", (60, 90), "white").save(root / "receipt.jpg")
    return root


def _answer(amount=23.8, quote="NET TOTAL: RM 23.80") -> ModelAnswer:
    return ModelAnswer(
        doc_type=DocType.RECEIPT, reasoning="paid", vendor="Salon du Chocolat", amount=amount,
        currency="MYR", issue_date=date(2018, 2, 19), due_date=None, is_recurring=False,
        period=None, confidence=0.9,
        evidence={"vendor": "SALON DU CHOCOLAT", "amount": quote, "issue_date": "19/02/2018",
                  "due_date": None},
    )  # fmt: skip


class Model:
    def __init__(self, answer):
        self.answer, self.prompts = answer, []

    def client_for(self, name):
        model = self

        class Client:
            def structured(self, **kw):
                model.prompts.append(kw["user_text"])
                return LLMResult(model.answer, name, Usage(100, 50), 10, 0.01)

        return Client()


def _clerk(folder, model, **llm):
    settings = Settings(watched_folders=[folder], llm=LLMSettings(**llm))
    clerk = PaperClerk(settings, conn=connect(":memory:"), client_for=model.client_for)
    clerk.scan()
    return clerk


def test_scanned_page_gets_ocr_text_kept_apart_from_its_own_text(folder, fake_ocr):
    clerk = _clerk(folder, Model(_answer()))
    [page] = repo.get_pages(clerk.conn, clerk.list_documents()[0]["id"])
    assert page.needs_vision and page.text == "" and page.ocr_text == RECEIPT


def test_ocr_text_is_never_sent_to_the_model(folder, fake_ocr):
    model = Model(_answer())
    clerk = _clerk(folder, model, check_scans_with_ocr=True)
    clerk.classify_pending()
    assert model.prompts and "SALON" not in model.prompts[0]


def test_switch_off_scans_still_wait_for_review(folder, fake_ocr):
    clerk = _clerk(folder, Model(_answer()), check_scans_with_ocr=False)
    r = clerk.classify_pending()
    assert r.review == 1


def test_switch_is_on_by_default():
    assert LLMSettings().check_scans_with_ocr


def test_switch_on_values_both_readings_agree_on_enter_the_library(folder, fake_ocr):
    clerk = _clerk(folder, Model(_answer()), check_scans_with_ocr=True)
    r = clerk.classify_pending()
    assert (r.accepted, r.review) == (1, 0)


def test_switch_on_a_misread_still_goes_to_review(folder, fake_ocr):
    clerk = _clerk(folder, Model(_answer(amount=23.88, quote="NET TOTAL: RM 23.88")),
                   check_scans_with_ocr=True)  # fmt: skip
    r = clerk.classify_pending()
    assert r.review == 1
    [item] = clerk.review_queue()
    assert any("amount" in reason for reason in item["reasons"])


def test_new_ocr_text_does_not_make_reads_stale(folder, monkeypatch):
    clerk = _clerk(folder, Model(_answer()))  # scanned without OCR
    clerk.classify_pending()
    doc_id = clerk.list_documents()[0]["id"]
    from paperclerk.ingest.parsers.image import ImageParser

    monkeypatch.setattr(ocr, "available", lambda: True)
    monkeypatch.setattr(ocr, "recognize", lambda image: RECEIPT)
    monkeypatch.setattr(ImageParser, "version", ImageParser.version + 1)
    r = clerk.scan()
    assert r.updated == 0  # the document's own text didn't change
    assert repo.get_pages(clerk.conn, doc_id)[0].ocr_text == RECEIPT
    assert repo.current_extraction(clerk.conn, doc_id) is not None  # not stale, not re-read


def test_cache_key_knows_whether_ocr_was_checked():
    pages = [Page("", True, RECEIPT)]
    kw = dict(model="m", vision_model=None, effort=None)
    assert cache.cache_key("s", pages, **kw) == cache.cache_key("s", [Page("", True)], **kw)
    on = cache.cache_key("s", pages, check_with_ocr=True, **kw)
    assert on != cache.cache_key("s", pages, **kw)
    assert on != cache.cache_key("s", [Page("", True, "other")], check_with_ocr=True, **kw)


def test_pieces_on_one_printed_line_are_joined_left_to_right():
    # (y middle, height, x, text): "Net Total" and "RM59.00" sit on one line
    pieces = [(0.80, 0.02, 0.6, "RM59.00"), (0.805, 0.02, 0.1, "Net Total"),
              (0.90, 0.02, 0.1, "SHOP"), (0.70, 0.02, 0.1, "CASH")]  # fmt: skip
    assert ocr._lines(pieces) == "SHOP\nNet Total RM59.00\nCASH"


def test_check_text_puts_recognised_text_after_the_documents_own():
    pages = [Page("Page one text"), Page("", True, "SCANNED TOTAL 9.00")]
    # page 2's own text is empty, so the pages' own text ends with the page break
    assert ocr.check_text(pages) == "Page one text\n\n" + ocr.SEPARATOR + "SCANNED TOTAL 9.00"
    assert ocr.check_text([Page("only text")]) == "only text"


def test_no_ocr_on_this_system_changes_nothing(folder):
    clerk = _clerk(folder, Model(_answer()), check_scans_with_ocr=True)  # conftest: no OCR
    [page] = repo.get_pages(clerk.conn, clerk.list_documents()[0]["id"])
    assert page.ocr_text == ""
    assert clerk.classify_pending().review == 1


@pytest.mark.skipif(sys.platform != "darwin", reason="Apple Vision is macOS only")
def test_real_recogniser_reads_printed_text(tmp_path, monkeypatch):
    from PIL import ImageDraw, ImageFont

    monkeypatch.setattr(ocr, "available", _REAL_AVAILABLE)
    if not ocr.available():
        pytest.skip("pyobjc Vision not installed")
    img = Image.new("RGB", (900, 300), "white")
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default(size=48)
    draw.text((40, 60), "Net Total", fill="black", font=font)
    draw.text((560, 60), "RM59.00", fill="black", font=font)
    draw.text((40, 180), "Thank you", fill="black", font=font)
    path = tmp_path / "r.png"
    img.save(path)
    text = ocr.recognize(Path(path).read_bytes())
    assert "Net Total RM59.00" in text and text.index("Net") < text.index("Thank")


def test_changed_recognised_text_makes_reads_stale(folder, monkeypatch):
    from paperclerk.ingest.parsers.image import ImageParser

    monkeypatch.setattr(ocr, "available", lambda: True)
    monkeypatch.setattr(ocr, "recognize", lambda image: RECEIPT)
    clerk = _clerk(folder, Model(_answer()), check_scans_with_ocr=True)
    assert clerk.classify_pending().accepted == 1  # let in on the strength of the OCR
    doc_id = clerk.list_documents()[0]["id"]
    monkeypatch.setattr(ocr, "recognize", lambda image: RECEIPT.replace("23.80", "28.80"))
    monkeypatch.setattr(ImageParser, "version", ImageParser.version + 1)
    assert clerk.scan().updated == 1
    assert repo.current_extraction(clerk.conn, doc_id) is None  # read again, checked again


def test_quote_cannot_be_stitched_across_own_and_recognised_text():
    from paperclerk.extract.verify import _flat, _quote_in

    text = ocr.check_text([Page("Amount ... Total"), Page("", True, "RM 23.80")])
    assert not _quote_in("Total RM 23.80", _flat(text))


def test_ocr_failure_never_stops_a_scan(folder, monkeypatch):
    def broken(*a, **kw):
        raise RuntimeError("renderer fell over")

    monkeypatch.setattr(ocr, "add_ocr", broken)
    clerk = _clerk(folder, Model(_answer()))
    assert clerk.list_documents()[0]["parse_status"] == "ok"


def test_a_big_heading_does_not_swallow_nearby_lines():
    pieces = [(0.80, 0.10, 0.1, "BIG SHOP"), (0.83, 0.02, 0.1, "Tel 123"),
              (0.77, 0.02, 0.1, "Total 9.00")]  # fmt: skip
    assert ocr._lines(pieces) == "Tel 123\nBIG SHOP\nTotal 9.00"


def test_wording_says_the_scan_was_checked_against_recognised_text():
    from paperclerk.extract.verify import Problem

    assert "recognised" in str(Problem("amount", "not in the document", True, True))


def test_with_the_switch_off_changed_ocr_text_costs_no_re_read(folder, monkeypatch):
    from paperclerk.ingest.parsers.image import ImageParser

    monkeypatch.setattr(ocr, "available", lambda: True)
    monkeypatch.setattr(ocr, "recognize", lambda image: RECEIPT)
    clerk = _clerk(folder, Model(_answer()), check_scans_with_ocr=False)
    clerk.classify_pending()
    doc_id = clerk.list_documents()[0]["id"]
    monkeypatch.setattr(ocr, "recognize", lambda image: RECEIPT.replace("23.80", "28.80"))
    monkeypatch.setattr(ImageParser, "version", ImageParser.version + 1)
    assert clerk.scan().updated == 0
    assert repo.current_extraction(clerk.conn, doc_id) is not None


def test_switch_on_without_recognised_text_changes_nothing(folder):
    # no OCR on this system (conftest): the plain check, the plain wording, the old cache key
    clerk = _clerk(folder, Model(_answer()))  # the default: switch on
    clerk.classify_pending()
    [item] = clerk.review_queue()
    assert any("can't be checked" in reason for reason in item["reasons"])
    assert not any("recognised" in reason for reason in item["reasons"])


def test_only_documents_with_recognised_text_are_checked_with_it():
    assert ocr.checked_with_ocr(True, [Page("", True, RECEIPT)])
    assert not ocr.checked_with_ocr(True, [Page("text"), Page("", True)])
    assert not ocr.checked_with_ocr(False, [Page("", True, RECEIPT)])
    # so the cache key without recognised text is the one the switch off gives
    pages, kw = [Page("", True)], dict(model="m", vision_model=None, effort=None)
    on = cache.cache_key("s", pages, check_with_ocr=ocr.checked_with_ocr(True, pages), **kw)
    assert on == cache.cache_key("s", pages, **kw)
