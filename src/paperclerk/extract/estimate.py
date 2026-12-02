"""About what reading documents will cost, before anything is spent.

Per document, four parts, added up:

1. Which model reads it: `model` for text, `vision_model` for documents with scanned pages.
2. What goes in: the document itself, known exactly before the call (its text, its scanned
   pages as images), plus the rules prompt. The prompt is written to the prompt cache once per
   model in a run (1.25x the input price) and read from it after that (the cache-read price).
3. What comes out: this model's average answer length over its recent reads.
4. Extra calls (retries, the stronger model, second reads): the share they added to this
   model's recent reads. Each extra call belongs to the read it followed.

Reads already made (the answer cache) cost nothing and aren't passed in here. The total gets a
MARGIN on top, so the estimate errs high: "ask above $1" should rarely miss a run that costs
more.

History is the last HISTORY_WINDOW calls in the call log the estimate is for (the app's own, or
the eval cache's). A model with fewer than MIN_READS reads there has no history yet: the
cautious defaults apply (FALLBACK_OUTPUT_TOKENS, FALLBACK_OVERHEAD).
"""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, field

from paperclerk.extract.inputs import IMAGE_LONG_EDGE, IMAGE_PATCH, _text_tokens
from paperclerk.extract.prompt import PROMPT_VERSION, SYSTEM_PROMPT
from paperclerk.ingest.parsers.base import ParsedDocument
from paperclerk.llm.base import Usage
from paperclerk.llm.pricing import base_model, cost_usd

MARGIN = 1.3
HISTORY_WINDOW = 200
MIN_READS = 10
FALLBACK_OUTPUT_TOKENS = 1_000  # measured reads give 250-1000
FALLBACK_OVERHEAD = 1.5  # retries and second reads, until measured
# The rules prompt plus the answer schema, when there's no measured size.
FALLBACK_PROMPT_TOKENS = math.ceil(len(SYSTEM_PROMPT) / 3) + 1_000
# An A4 page rendered at IMAGE_LONG_EDGE: about 1414 x 2000 pixels.
IMAGE_TOKENS_PER_PAGE = math.ceil(IMAGE_LONG_EDGE / 1.414 / IMAGE_PATCH) * math.ceil(
    IMAGE_LONG_EDGE / IMAGE_PATCH
)
_PRICIEST = "claude-opus-5-5"  # stands in for a model with no known price


@dataclass(frozen=True)
class ModelHistory:
    reads: int
    output_tokens: float  # average per read
    prompt_tokens: float  # average written to or read from the prompt cache per read (0: none)
    overhead: float  # cost of a read plus the extra calls after it / cost of the read alone


@dataclass(frozen=True)
class History:
    models: dict[str, ModelHistory] = field(default_factory=dict)

    @classmethod
    def from_db(
        cls,
        conn: sqlite3.Connection,
        *,
        effort: str | None = None,
        prompt_version: str = PROMPT_VERSION,
    ) -> History:
        """From the call log: per model, its last HISTORY_WINDOW reads made the way the next
        run will be (same effort, same prompt version), each with the extra calls that followed
        it. One document's calls are written together, so they sit next to each other."""
        rows = conn.execute(
            "SELECT purpose, asked_model, output_tokens, cache_read_tokens, cache_write_tokens, "
            "cost_usd, error FROM llm_calls WHERE effort IS ? AND prompt_version IS ? "
            "AND id > (SELECT COALESCE(MAX(id), 0) - ? FROM llm_calls) ORDER BY id",
            (effort, prompt_version, HISTORY_WINDOW * 20),
        ).fetchall()
        # A read and the extra calls after it, as [model, read row, total cost].
        groups: list[list] = []
        for r in rows:
            if r["purpose"] == "read":
                groups.append([base_model(r["asked_model"]), r, r["cost_usd"] or 0.0])
            elif groups:
                groups[-1][2] += r["cost_usd"] or 0.0
        by_model: dict[str, list] = {}
        for g in groups:
            by_model.setdefault(g[0], []).append(g)
        models = {}
        for name, gs in by_model.items():
            recent = gs[-HISTORY_WINDOW:]
            answered = [g[1] for g in recent if g[1]["error"] is None]
            if not answered:
                continue
            cached = [
                (r["cache_read_tokens"] or 0) + (r["cache_write_tokens"] or 0) for r in answered
            ]
            cached = [c for c in cached if c > 0]
            read_cost = sum(r["cost_usd"] or 0.0 for r in answered) / len(answered)
            # Everything these documents cost, against what the estimate prices per document
            # (one answered read): failed and cut-off reads, retries and second reads all count.
            all_cost = sum(g[2] for g in recent)
            models[name] = ModelHistory(
                reads=len(answered),
                output_tokens=sum(r["output_tokens"] or 0 for r in answered) / len(answered),
                # averaged over reads that used the cache; 0 when none did
                prompt_tokens=sum(cached) / len(cached) if cached else 0.0,
                overhead=(all_cost / (len(recent) * read_cost) if read_cost else FALLBACK_OVERHEAD),
            )
        return cls(models)

    def for_model(self, model: str) -> ModelHistory | None:
        h = self.models.get(base_model(model))
        return h if h is not None and h.reads >= MIN_READS else None


def model_for(doc: ParsedDocument, model: str, vision_model: str | None) -> str:
    return vision_model if doc.needs_vision and vision_model else model


def _document_tokens(doc: ParsedDocument) -> int:
    tokens = 0
    for page in doc.pages:
        tokens += _text_tokens(page.text)
        if page.needs_vision:
            tokens += IMAGE_TOKENS_PER_PAGE
    return tokens


def estimate(
    docs: Iterable[ParsedDocument],
    *,
    model: str,
    vision_model: str | None,
    history: History | None = None,
) -> float:
    """USD to read these documents once each, with the margin on top."""
    history = history or History()
    cached_prompt: set[str] = set()  # models whose prompt is already in the cache this run
    total = 0.0
    for doc in docs:
        m = model_for(doc, model, vision_model)
        h = history.for_model(m)
        output = h.output_tokens if h else FALLBACK_OUTPUT_TOKENS
        prompt = h.prompt_tokens if h and h.prompt_tokens else FALLBACK_PROMPT_TOKENS
        caches = h is None or h.prompt_tokens > 0  # measured: does this model cache at all?
        usage = Usage(input_tokens=_document_tokens(doc), output_tokens=round(output))
        if not caches:
            usage = Usage(usage.input_tokens + round(prompt), usage.output_tokens)
        elif m in cached_prompt:
            usage = Usage(usage.input_tokens, usage.output_tokens, cache_read_tokens=round(prompt))
        else:
            usage = Usage(usage.input_tokens, usage.output_tokens, cache_write_tokens=round(prompt))
            cached_prompt.add(m)
        cost = cost_usd(m, usage)
        if cost is None:
            cost = cost_usd(_PRICIEST, usage) or 0.0
        total += cost * (h.overhead if h else FALLBACK_OVERHEAD)
    return total * MARGIN


def worst_case(doc: ParsedDocument, *, model: str, vision_model: str | None) -> float:
    """The most one document can cost: a read and its retry that both fail, the stronger model
    answering, and a second read by the model above that; each with the longest answer allowed
    and the prompt written to the cache. What the monthly budget checks before each read, so a
    month never ends above it."""
    from paperclerk.extract.classifier import attempt_plan, stronger
    from paperclerk.llm.anthropic_client import MAX_TOKENS

    plan = attempt_plan(model_for(doc, model, vision_model))
    above = stronger(plan[-1])
    if above:
        plan.append(above)  # the second read after a failed check
    # Generous on purpose: 2 characters a token, and the schema with room to spare.
    prompt = math.ceil(len(SYSTEM_PROMPT) / 2) + 1_500
    total = 0.0
    for m in plan:
        usage = Usage(
            input_tokens=_document_tokens(doc), output_tokens=MAX_TOKENS, cache_write_tokens=prompt
        )
        total += cost_usd(m, usage) or cost_usd(_PRICIEST, usage) or 0.0
    return total
