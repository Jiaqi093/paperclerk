"""FastAPI shell over core.PaperClerk, consumed by the Next.js app in web/."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from typing import Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from pydantic import BaseModel, Field

from paperclerk import __version__
from paperclerk.config import Settings, load_settings
from paperclerk.core import AnswerChanged, NoSuchDocument, PaperClerk
from paperclerk.core.jobs import CantStop, JobRunner, NoSuchJob, ReadInProgress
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


class EstimateOut(BaseModel):
    count: int  # documents waiting to be read
    doc_ids: list[int]  # which: a read of them names them, so it reads exactly these
    usd: float  # about what reading them costs
    confirm_above_usd: float  # llm.confirm_above_usd
    needs_confirm: bool  # usd is above it: ask "are you sure?" before starting


class JobIn(BaseModel):
    kind: Literal["scan", "extract"]
    # A read: the estimate the person was shown (how many documents, about what cost), and
    # whether they confirmed a cost above confirm_above_usd. Exactly those documents are read;
    # if reading them would now cost more than shown, nothing starts.
    count: int | None = Field(None, ge=1)
    doc_ids: list[int] | None = Field(None, max_length=100_000)  # from the estimate, if given
    approved_usd: float | None = Field(None, ge=0, allow_inf_nan=False)
    confirmed: bool = False


class JobOut(BaseModel):
    id: int
    kind: str
    status: str  # queued, running, done, failed, stopped, interrupted
    params: dict[str, Any]
    done: int  # files (scan) or documents (read) dealt with
    total: int | None  # None: not known yet (a scan)
    current: str | None  # the file being worked on
    current_since: str | None  # since when (a read waiting long on the model shows it)
    cost_usd: float | None
    result: dict[str, Any] | None  # ScanResult / ExtractRunResult, when finished
    error: str | None
    stop_requested: bool
    created_at: str
    started_at: str | None
    finished_at: str | None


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


class DateFoundOut(BaseModel):
    printed: str  # as written in the document ("12/01/26")
    iso: str  # what it means ("2026-01-12")
    context: str  # the line it's on ("Booked on 12/01/26")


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
    dates: list[DateFoundOut]  # dates written in the document, to pick from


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


def max_spend(estimate_usd: float) -> float:
    """The most a read may spend: twice its estimate, and at least 10 cents more (retries after
    a busy API, a second read by a stronger model). The monthly budget still applies."""
    return round(max(2 * estimate_usd, estimate_usd + 0.10), 4)


def create_app(settings: Settings | None = None, *, run_jobs: bool = True) -> FastAPI:
    """`run_jobs`: start the background worker (tests may run jobs themselves)."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        yield
        app.state.jobs.close()  # a read stops after the document it's on

    app = FastAPI(title="paperclerk", version=__version__, lifespan=lifespan)
    app.state.clerk = PaperClerk(
        settings or load_settings(os.environ.get("PAPERCLERK_CONFIG", "config.toml"))
    )
    app.state.jobs = JobRunner(app.state.clerk)
    if run_jobs:
        app.state.jobs.start()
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

    def jobs(request: Request) -> JobRunner:
        return request.app.state.jobs

    @app.get("/api/extract/estimate", response_model=EstimateOut)
    def extract_estimate(c: PaperClerk = Depends(clerk)) -> EstimateOut:
        doc_ids = c.due_documents()
        count, usd = c.estimate_pending(doc_ids=doc_ids)
        limit = c.settings.llm.confirm_above_usd
        return EstimateOut(
            count=count, doc_ids=doc_ids, usd=usd, confirm_above_usd=limit,
            needs_confirm=usd > limit,
        )  # fmt: skip

    @app.post("/api/jobs", response_model=JobOut, status_code=201)
    def submit_job(
        body: JobIn, c: PaperClerk = Depends(clerk), j: JobRunner = Depends(jobs)
    ) -> dict:
        if body.kind == "scan":
            return j.submit("scan")
        # A read costs money: the documents the person saw the estimate for, at no more than
        # the cost they saw, and above confirm_above_usd only when they said yes to it.
        if body.count is None or body.approved_usd is None:
            raise HTTPException(status_code=422, detail="read from an estimate (count, cost)")
        # The documents shown, of those still due; without a list, the oldest `count` due.
        doc_ids = c.due_documents(limit=body.count, doc_ids=body.doc_ids)
        if not doc_ids:
            raise HTTPException(status_code=422, detail="nothing to read")
        count, usd = c.estimate_pending(doc_ids=doc_ids)
        if usd > body.approved_usd * 1.01 + 1e-6:  # rounding aside, not more than shown
            raise HTTPException(
                status_code=409,
                detail=f"reading these now costs about ${usd:.2f}, more than the "
                f"${body.approved_usd:.2f} shown: look at the estimate again",
            )
        limit = c.settings.llm.confirm_above_usd
        if usd > limit and not body.confirmed:
            raise HTTPException(
                status_code=409,
                detail=f"about ${usd:.2f} for {count} document(s), above your "
                f"confirm_above_usd (${limit:.2f}): confirm first",
            )
        params = {"doc_ids": doc_ids, "estimate_usd": round(usd, 4), "max_usd": max_spend(usd)}
        try:
            return j.submit("extract", params)
        except ReadInProgress as e:
            raise HTTPException(status_code=409, detail=str(e)) from e

    @app.get("/api/jobs", response_model=list[JobOut])
    def list_jobs(limit: int = 20, j: JobRunner = Depends(jobs)) -> list[dict]:
        return j.recent(limit=max(1, min(limit, 200)))

    @app.get("/api/jobs/{job_id}", response_model=JobOut)
    def get_job(job_id: int, j: JobRunner = Depends(jobs)) -> dict:
        try:
            return j.get(job_id)
        except NoSuchJob as e:
            raise HTTPException(status_code=404, detail="no such job") from e

    @app.post("/api/jobs/{job_id}/stop", response_model=JobOut)
    def stop_job(job_id: int, j: JobRunner = Depends(jobs)) -> dict:
        try:
            return j.stop(job_id)
        except NoSuchJob as e:
            raise HTTPException(status_code=404, detail="no such job") from e
        except CantStop as e:
            raise HTTPException(status_code=409, detail=str(e)) from e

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
