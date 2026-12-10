"""F2 review: a person confirms, corrects or fills in a document's answer. Their answer is a row
of its own that outranks every read; the model's answer stays as it was. No API calls."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest
from PIL import Image

from paperclerk.config import LLMSettings, Settings
from paperclerk.core import AnswerChanged, NoSuchDocument, PaperClerk
from paperclerk.db import connect, repo
from paperclerk.extract.schemas import DocType, ModelAnswer
from paperclerk.ingest.parsers import Page
from paperclerk.llm.base import LLMError, LLMResult, Usage

BILL = "Origin Energy\nAmount due $236.46\nNew charges due 05 Aug 2026"
VALUES = dict(doc_type="invoice", vendor="Origin Energy", amount=236.46, currency="AUD",
              issue_date=None, due_date=date(2026, 8, 5), is_recurring=True,
              period="monthly")  # fmt: skip


def _answer(confidence=0.5) -> ModelAnswer:
    return ModelAnswer(
        doc_type=DocType.INVOICE, reasoning="a bill", vendor="Origin Energy", amount=214.37,
        currency="AUD", issue_date=None, due_date=date(2026, 8, 5), is_recurring=True,
        period="monthly", confidence=confidence,
        evidence={"vendor": "Origin Energy", "amount": "Amount due $236.46", "issue_date": None,
                  "due_date": "New charges due 05 Aug 2026"},
    )  # fmt: skip


class Model:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)

    def client_for(self, name):
        model = self

        class Client:
            def structured(self, **kw):
                outcome = model.outcomes.pop(0) if model.outcomes else "invalid"
                if isinstance(outcome, str):
                    raise LLMError(outcome, "no", model=name)
                return LLMResult(outcome, name, Usage(100, 50), 10, 0.01)

        return Client()


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    root = tmp_path / "inbox"
    root.mkdir()
    (root / "bill.txt").write_text(BILL, encoding="utf-8")
    return root


def _clerk(folder: Path, model: Model) -> PaperClerk:
    settings = Settings(watched_folders=[folder], llm=LLMSettings(model="claude-opus-5-5"))
    clerk = PaperClerk(settings, conn=connect(":memory:"), client_for=model.client_for)
    clerk.scan()
    return clerk


def _in_review(folder: Path) -> tuple[PaperClerk, int, int]:
    clerk = _clerk(folder, Model(_answer()))  # low confidence: review
    clerk.classify_pending()
    [item] = clerk.review_queue()
    return clerk, item["document_id"], item["extraction_id"]


def test_queue_items_name_their_file(folder):
    clerk, _, _ = _in_review(folder)
    assert clerk.review_queue()[0]["file_name"] == "bill.txt"


def test_a_correction_is_stored_apart_and_leaves_the_queue(folder):
    clerk, doc_id, model_id = _in_review(folder)
    r = clerk.verify(doc_id, VALUES, based_on=model_id)
    assert r.saved and r.warnings == []
    assert clerk.review_queue() == []
    current = repo.current_extraction(clerk.conn, doc_id)
    assert current["id"] == r.extraction_id and current["human_verified"] == 1
    assert (current["amount"], current["based_on"], current["model"]) == (236.46, model_id, None)
    # the model's answer is kept as it was, for evals
    old = clerk.conn.execute("SELECT * FROM extractions WHERE id = ?", (model_id,)).fetchone()
    assert (old["amount"], old["human_verified"]) == (214.37, 0)


def test_a_verified_answer_is_never_read_again(folder):
    clerk, doc_id, model_id = _in_review(folder)
    clerk.verify(doc_id, VALUES, based_on=model_id)
    assert repo.documents_to_extract(clerk.conn) == []


def test_a_value_not_in_the_document_asks_first(folder):
    clerk, doc_id, model_id = _in_review(folder)
    r = clerk.verify(doc_id, {**VALUES, "amount": 236.0}, based_on=model_id)
    assert not r.saved and r.warnings == ["amount 236.00 isn't written in the document"]
    assert len(clerk.review_queue()) == 1  # nothing saved
    r = clerk.verify(doc_id, {**VALUES, "amount": 236.0}, based_on=model_id, force=True)
    assert r.saved and repo.current_extraction(clerk.conn, doc_id)["amount"] == 236.0


def test_an_answer_that_changed_since_it_was_opened_isnt_overwritten(folder):
    clerk, doc_id, model_id = _in_review(folder)
    first = clerk.verify(doc_id, VALUES, based_on=model_id)  # another window saved first
    with pytest.raises(AnswerChanged):
        clerk.verify(doc_id, {**VALUES, "vendor": "Origin"}, based_on=model_id)
    assert repo.current_extraction(clerk.conn, doc_id)["id"] == first.extraction_id
    # editing the verified answer again is fine, based on it
    again = clerk.verify(doc_id, {**VALUES, "vendor": "Origin"}, based_on=first.extraction_id)
    assert repo.current_extraction(clerk.conn, doc_id)["id"] == again.extraction_id


def test_a_document_with_no_answer_can_be_filled_in(folder):
    clerk = _clerk(folder, Model())  # every read fails
    clerk.classify_pending()
    clerk.classify_pending()  # tried once more, then left for review
    [item] = clerk.review_queue()
    assert item["extraction_id"] is None
    detail = clerk.document(item["document_id"])
    assert detail["answer"] is None and detail["failure"]
    r = clerk.verify(item["document_id"], VALUES, based_on=None)
    assert r.saved and clerk.review_queue() == []


def test_not_a_bill_is_a_correction_too(folder):
    clerk, doc_id, model_id = _in_review(folder)
    values = dict.fromkeys(VALUES) | {"doc_type": "disposable"}
    assert clerk.verify(doc_id, values, based_on=model_id).saved
    assert repo.current_extraction(clerk.conn, doc_id)["doc_type"] == "disposable"


def test_document_detail_has_pages_answer_quotes_and_reasons(folder):
    clerk, doc_id, model_id = _in_review(folder)
    d = clerk.document(doc_id)
    assert d["file_name"] == "bill.txt" and d["in_review"]
    assert d["pages"] == [{"text": BILL, "needs_vision": False, "ocr_text": ""}]
    a = d["answer"]
    assert a["id"] == model_id and a["amount"] == 214.37 and a["is_recurring"] is True
    assert a["evidence"]["amount"] == "Amount due $236.46"
    assert any("confidence" in r for r in a["reasons"])
    assert d["dates"] == [  # to pick from when filling in a date
        {"printed": "05 Aug 2026", "iso": "2026-08-05", "context": "New charges due 05 Aug 2026"}
    ]
    assert clerk.document(999) is None


def test_a_scan_without_recognised_text_says_it_cant_be_checked(tmp_path):
    root = tmp_path / "inbox"
    root.mkdir()
    Image.new("RGB", (40, 40), "white").save(root / "r.png")
    clerk = _clerk(root, Model())
    doc_id = clerk.list_documents()[0]["id"]
    r = clerk.verify(doc_id, VALUES, based_on=None)
    assert not r.saved and all("scanned page" in w for w in r.warnings)


def test_the_file_is_served_only_while_a_local_copy_holds_its_content(folder):
    clerk, doc_id, _ = _in_review(folder)
    assert clerk.document_file(doc_id) == (BILL.encode(), "text/plain")
    (folder / "bill.txt").write_text("changed", encoding="utf-8")
    assert clerk.document_file(doc_id) is None
    assert clerk.document_file(999) is None


def test_an_unreadable_document_has_nothing_to_verify(tmp_path):
    root = tmp_path / "inbox"
    root.mkdir()
    (root / "broken.pdf").write_bytes(b"not a pdf")
    clerk = _clerk(root, Model())
    doc_id = clerk.list_documents()[0]["id"]
    with pytest.raises(ValueError):
        clerk.verify(doc_id, VALUES, based_on=None)
    with pytest.raises(NoSuchDocument):
        clerk.verify(999, VALUES, based_on=None)


# --- the API ------------------------------------------------------------------------------


@pytest.fixture
def api(folder, tmp_path):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from paperclerk.api.app import create_app

    settings = Settings(watched_folders=[folder], db_path=tmp_path / "t.db")
    app = create_app(settings)
    clerk: PaperClerk = app.state.clerk
    clerk._client_for = Model(_answer()).client_for
    clerk.scan()
    clerk.classify_pending()
    return TestClient(app, base_url="http://localhost")


def _body(**kw):
    return {"based_on": None, **{k: (v.isoformat() if isinstance(v, date) else v)
                                 for k, v in VALUES.items()}, **kw}  # fmt: skip


def test_api_review_flow(api):
    [item] = api.get("/api/review").json()
    assert item["file_name"] == "bill.txt" and item["amount"] == 214.37
    doc_id, model_id = item["document_id"], item["extraction_id"]
    detail = api.get(f"/api/documents/{doc_id}").json()
    assert detail["answer"]["evidence"]["amount"] == "Amount due $236.46"

    asked = api.post(f"/api/documents/{doc_id}/verify", json=_body(based_on=model_id, amount=1.0))
    assert asked.json() == {"saved": False, "extraction_id": None,
                            "warnings": ["amount 1.00 isn't written in the document"]}  # fmt: skip
    saved = api.post(f"/api/documents/{doc_id}/verify", json=_body(based_on=model_id)).json()
    assert saved["saved"] and api.get("/api/review").json() == []
    stale = api.post(f"/api/documents/{doc_id}/verify", json=_body(based_on=model_id))
    assert stale.status_code == 409


def test_api_rejects_bad_values_and_unknown_documents(api):
    doc_id = api.get("/api/review").json()[0]["document_id"]
    assert (
        api.post(f"/api/documents/{doc_id}/verify", json=_body(currency="aud")).status_code == 422
    )
    assert (
        api.post(f"/api/documents/{doc_id}/verify", json=_body(doc_type="bill")).status_code == 422
    )
    assert api.post("/api/documents/999/verify", json=_body()).status_code == 404
    assert api.get("/api/documents/999").status_code == 404
    assert api.get("/api/documents/999/file").status_code == 404


def test_api_serves_the_file_to_look_at_never_to_run(api):
    doc_id = api.get("/api/review").json()[0]["document_id"]
    r = api.get(f"/api/documents/{doc_id}/file")
    assert r.status_code == 200 and r.content == BILL.encode()
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in r.headers["content-security-policy"]


def test_a_later_read_never_replaces_a_persons_answer(folder, monkeypatch):
    clerk, doc_id, model_id = _in_review(folder)
    mine = clerk.verify(doc_id, VALUES, based_on=model_id).extraction_id
    from paperclerk.ingest.parsers.base import ParsedDocument
    from paperclerk.ingest.parsers.text import TextParser

    # a newer parser reads the same file into different text: reads go stale, mine doesn't
    monkeypatch.setattr(TextParser, "version", TextParser.version + 1)
    monkeypatch.setattr(
        TextParser, "parse",
        lambda self, data, path: ParsedDocument("text/plain", (Page(BILL + " (v2)"),)),
    )  # fmt: skip
    assert clerk.scan().updated == 1
    assert repo.current_extraction(clerk.conn, doc_id)["id"] == mine
    assert repo.documents_to_extract(clerk.conn) == []
    # and a read stored after mine doesn't replace it either
    repo.insert_extraction(
        clerk.conn, doc_id, {"doc_type": "invoice", "confidence": 0.99}, model="m",
        prompt_version="p", review_reasons=[], evidence_json=None, raw_json=None, cost_usd=None,
    )  # fmt: skip
    assert repo.current_extraction(clerk.conn, doc_id)["id"] == mine


def test_an_answer_in_the_library_can_be_corrected_too(folder):
    clerk = _clerk(folder, Model(_answer(confidence=0.99).model_copy(update={"amount": 236.46})))
    clerk.classify_pending()
    assert clerk.review_queue() == []
    doc_id = clerk.list_documents()[0]["id"]
    current = repo.current_extraction(clerk.conn, doc_id)["id"]
    with pytest.raises(AnswerChanged):  # it has an answer: None isn't what's on screen
        clerk.verify(doc_id, VALUES, based_on=None)
    assert clerk.verify(doc_id, {**VALUES, "vendor": "Origin"}, based_on=current).saved
    d = clerk.document(doc_id)["answer"]
    assert (d["model"], d["human_verified"], d["evidence"], d["vendor"]) == (
        None, True, None, "Origin"
    )  # fmt: skip


@pytest.mark.parametrize(
    "change, warning",
    [
        ({"currency": None}, "an amount with no currency"),
        ({"is_recurring": False}, "repeats monthly but marked as not recurring"),
        ({"issue_date": date(2026, 9, 1)}, "the due date is before the issue date"),
        ({"doc_type": "disposable"}, "marked disposable but has an amount or due date"),
    ],
)
def test_values_that_dont_go_together_ask_first(folder, change, warning):
    clerk, doc_id, model_id = _in_review(folder)
    r = clerk.verify(doc_id, {**VALUES, **change}, based_on=model_id)
    assert not r.saved and warning in r.warnings


def test_a_blank_company_is_no_company_and_amounts_have_cents_at_most(folder):
    clerk, doc_id, model_id = _in_review(folder)
    r = clerk.verify(doc_id, {**VALUES, "vendor": "  "}, based_on=model_id)
    assert r.saved and repo.current_extraction(clerk.conn, doc_id)["vendor"] is None
    with pytest.raises(ValueError):
        clerk.verify(doc_id, {**VALUES, "amount": 236.456}, based_on=r.extraction_id)


def test_migration_adds_based_on_to_an_existing_database(tmp_path):
    from paperclerk.db import init_db

    path = tmp_path / "old.db"
    conn = connect(path)
    init_db(conn)
    conn.close()
    conn = connect(path)
    init_db(conn)  # again: already at the latest version
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(extractions)")}
    assert "based_on" in cols


def test_api_answers_only_requests_addressed_to_this_machine(api):
    assert api.get("/api/review", headers={"host": "attacker.example"}).status_code == 400
    assert api.get("/api/review", headers={"host": "127.0.0.1:8000"}).status_code == 200


def test_api_serves_each_type_its_own_way(folder, tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from paperclerk.api.app import create_app

    Image.new("RGB", (20, 20), "white").save(folder / "r.png")
    Image.new("RGB", (20, 20), "white").save(folder / "c.pdf")  # a one-page scanned PDF
    app = create_app(Settings(watched_folders=[folder], db_path=tmp_path / "t.db"))
    clerk: PaperClerk = app.state.clerk
    clerk.scan()
    client = TestClient(app, base_url="http://localhost")
    ids = {Path(d["path"]).name: d["id"] for d in client.get("/api/documents").json()}

    text = client.get(f"/api/documents/{ids['bill.txt']}/file")
    assert text.headers["content-type"] == "text/plain; charset=utf-8"
    assert "sandbox" in text.headers["content-security-policy"]
    image = client.get(f"/api/documents/{ids['r.png']}/file")
    assert image.headers["content-type"] == "image/png"
    assert "sandbox" in image.headers["content-security-policy"]
    pdf = client.get(f"/api/documents/{ids['c.pdf']}/file")
    assert pdf.headers["content-type"] == "application/pdf"
    assert pdf.headers["content-disposition"] == "inline"
    assert "content-security-policy" not in pdf.headers  # the PDF viewer won't open sandboxed


def test_api_verify_on_an_unreadable_document_is_refused(folder, tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from paperclerk.api.app import create_app

    (folder / "broken.pdf").write_bytes(b"not a pdf")
    app = create_app(Settings(watched_folders=[folder], db_path=tmp_path / "t.db"))
    app.state.clerk.scan()
    client = TestClient(app, base_url="http://localhost")
    ids = {Path(d["path"]).name: d["id"] for d in client.get("/api/documents").json()}
    r = client.post(f"/api/documents/{ids['broken.pdf']}/verify", json=_body())
    assert r.status_code == 422
