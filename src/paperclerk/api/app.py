"""FastAPI shell over core.PaperClerk, consumed by the Next.js app in web/."""

from __future__ import annotations

import os
import sqlite3
from datetime import date

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from pydantic import BaseModel, Field

from paperclerk import __version__
from paperclerk.config import Settings, load_settings
from paperclerk.core import AnswerChanged, NoSuchDocument, PaperClerk, ScanInProgress
from paperclerk.extract.schemas import DocType, Period


class Health(BaseModel):
    status: str
    version: str


class DocumentOut(BaseModel):
    id: int
    path: str | None
    source: str
    mime_type: str | None
    size_bytes: int | None
    parse_status: str | None  # ok / unsupported / failed; None = not parsed yet
    parse_error: str | None  # why parsing failed, for the user
    needs_vision: bool  # some page has no usable text: F2 sends it to the vision model
    created_at: str


class ScanOut(BaseModel):
    seen: int
    new: int
    updated: int
    removed: int
    skipped: list[str]
    failed: list[str]
    cloud_only: list[str]
    reasons: dict[str, str]  # failed path -> why


class ReviewItemOut(BaseModel):
    document_id: int
    extraction_id: int | None  # None: the model gave no answer; the person fills it in
    file_name: str
    reasons: list[str]
    doc_type: str | None = None
    vendor: str | None = None
    amount: float | None = None
    currency: str | None = None
    issue_date: str | None = None
    due_date: str | None = None
    confidence: float | None = None


class PageOut(BaseModel):
    text: str
    needs_vision: bool
    ocr_text: str  # recognised on the device; never sent to the model


class AnswerOut(BaseModel):
    id: int
    doc_type: str
    vendor: str | None
    amount: float | None
    currency: str | None
    issue_date: str | None
    due_date: str | None
    is_recurring: bool | None
    period: str | None
    confidence: float
    model: str | None  # None: a person's answer
    human_verified: bool
    reasons: list[str]  # why it's in review; [] when it went into the library
    evidence: dict[str, str | None] | None  # the model's quote for each value
    created_at: str


class DocumentDetailOut(BaseModel):
    id: int
    file_name: str
    mime_type: str | None
    source: str
    parse_status: str | None
    pages: list[PageOut]
    answer: AnswerOut | None
    in_review: bool
    failure: str | None  # the last failed read, when there's no answer


class VerifyIn(BaseModel):
    """A person's answer: confirm the model's as it is, correct it, or fill it in."""

    based_on: int | None  # the answer on screen; None: there was none
    force: bool = False  # save even if a value isn't written in the document
    doc_type: DocType
    vendor: str | None = Field(None, max_length=200)
    amount: float | None = Field(None, allow_inf_nan=False)
    currency: str | None = Field(None, pattern=r"^[A-Z]{3}$")
    issue_date: date | None = None
    due_date: date | None = None
    is_recurring: bool | None = None
    period: Period | None = None


class VerifyOut(BaseModel):
    saved: bool
    extraction_id: int | None
    warnings: list[str]


# Types shown in the page as they are; anything else (DOCX) is a download. Text is decoded as
# UTF-8, as the parser reads it.
_INLINE = {"application/pdf", "image/png", "image/jpeg", "image/webp", "text/plain"}
# Only requests addressed to this machine: a web page that points its own domain at 127.0.0.1
# (DNS rebinding) must not read documents or save answers.
_HOSTS = ["localhost", "127.0.0.1", "[::1]"]


def create_app(settings: Settings | None = None) -> FastAPI:
    app = FastAPI(title="paperclerk", version=__version__)
    app.state.clerk = PaperClerk(
        settings or load_settings(os.environ.get("PAPERCLERK_CONFIG", "config.toml"))
    )
    extra_hosts = os.environ.get("PAPERCLERK_ALLOWED_HOSTS", "")
    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=_HOSTS + [h.strip() for h in extra_hosts.split(",") if h.strip()],
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[os.environ.get("PAPERCLERK_WEB_ORIGIN", "http://localhost:3000")],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    def clerk(request: Request) -> PaperClerk:
        return request.app.state.clerk

    @app.get("/api/health", response_model=Health)
    def health() -> Health:
        return Health(status="ok", version=__version__)

    @app.get("/api/documents", response_model=list[DocumentOut])
    def documents(limit: int = 100, c: PaperClerk = Depends(clerk)) -> list[dict]:
        return c.list_documents(limit=limit)

    @app.post("/api/scan", response_model=ScanOut)
    def scan(c: PaperClerk = Depends(clerk)) -> ScanOut:
        try:
            r = c.scan()
        except ScanInProgress as e:
            raise HTTPException(status_code=409, detail=str(e)) from e
        return ScanOut(
            seen=r.seen,
            new=r.new,
            updated=r.updated,
            removed=r.removed,
            skipped=r.skipped,
            failed=r.failed,
            cloud_only=r.cloud_only,
            reasons=r.reasons,
        )

    @app.get("/api/review", response_model=list[ReviewItemOut])
    def review(c: PaperClerk = Depends(clerk)) -> list[dict]:
        return c.review_queue()

    @app.get("/api/documents/{doc_id}", response_model=DocumentDetailOut)
    def document(doc_id: int, c: PaperClerk = Depends(clerk)) -> dict:
        found = c.document(doc_id)
        if found is None:
            raise HTTPException(status_code=404, detail="no such document")
        return found

    @app.get("/api/documents/{doc_id}/file")
    def document_file(doc_id: int, c: PaperClerk = Depends(clerk)) -> Response:
        found = c.document_file(doc_id)
        if found is None:
            raise HTTPException(
                status_code=404, detail="no local copy of this document (moved, changed or cloud)"
            )
        data, mime = found
        headers = {"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"}
        if mime not in _INLINE:
            headers["Content-Disposition"] = "attachment"
            return Response(data, media_type="application/octet-stream", headers=headers)
        headers["Content-Disposition"] = "inline"
        if mime != "application/pdf":
            # Shown to look at, never run: no scripts from a document on this origin. (Not on a
            # PDF: the browser's PDF viewer won't open in a sandbox; it runs in its own.)
            headers["Content-Security-Policy"] = "sandbox; default-src 'none'; img-src 'self'"
        if mime == "text/plain":
            mime = "text/plain; charset=utf-8"
        return Response(data, media_type=mime, headers=headers)

    @app.post("/api/documents/{doc_id}/verify", response_model=VerifyOut)
    def verify(doc_id: int, body: VerifyIn, c: PaperClerk = Depends(clerk)) -> VerifyOut:
        values = body.model_dump(exclude={"based_on", "force"})
        try:
            r = c.verify(doc_id, values, based_on=body.based_on, force=body.force)
        except NoSuchDocument as e:
            raise HTTPException(status_code=404, detail="no such document") from e
        except AnswerChanged as e:
            raise HTTPException(status_code=409, detail=str(e)) from e
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e)) from e
        except sqlite3.OperationalError as e:
            if "locked" not in str(e) and "busy" not in str(e):
                raise
            # the database is busy (a long write elsewhere)
            raise HTTPException(status_code=503, detail="busy, try again") from e
        return VerifyOut(saved=r.saved, extraction_id=r.extraction_id, warnings=r.warnings)

    # Planned: /api/bills, /api/subscriptions (F5)
    #          /api/plans, /api/plans/{id}/approve, /api/batches/{id}/undo (F4)
    return app
