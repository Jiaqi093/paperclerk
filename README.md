# paperclerk

> A local-first AI agent that finds your invoices, bills and subscriptions across email and folders — and organizes them safely, with preview and undo.

## Why

Personal admin is scattered: an invoice in a Gmail attachment, the same invoice in Downloads,
a renewal notice buried in the inbox. paperclerk pulls these together, extracts what matters
(vendor, amount, due date, renewal period), and proposes a tidy folder structure that you
approve before anything moves. Your documents never leave your machine except for the model call.

## Architecture

```
            ┌──────────── web/ (Next.js) ────────────┐
            │  Documents · Bills · Organize preview   │
            └───────────────────┬─────────────────────┘
                                │ REST
 CLI (Typer) ──┐        ┌───────▼────────┐        ┌── MCP server (Claude Desktop, Cursor)
               └───────►│  core/service  │◄───────┘
                        └───────┬────────┘
     ┌──────────────┬───────────┼──────────────┬───────────────┐
  ingest/ (F1)  extract/ (F2)  sources/ (F3)  organize/ (F4)  ask/ (F5)
  scan, hash,   classify +     Gmail          LangGraph:      LangGraph:
  parse         structured     read-only      plan → approve  tool-using Q&A
                extraction                    → execute/undo  with citations
                        └───────────┬────────────┘
                              SQLite (db/)
```

Design decisions and trade-offs live in [docs/architecture.md](docs/architecture.md).

## Features (MVP)

| # | Feature | Status |
|---|---|---|
| F1 | Local file ingest & incremental indexing | ✅ PDF, DOCX, images, text; per-page text; scans flagged for vision |
| F2 | Classification & structured extraction with confidence + review queue | ✅ extraction with quotes, source/evidence check (scans checked against on-device OCR), library or review, review UI, background scans and reads with progress and a cost check, cost log and cache |
| F3 | Gmail (read-only) sync, cross-source dedupe | ⚪ |
| F4 | Organize agent: plan → preview → approve → execute, with undo | ⚪ |
| F5 | Bills dashboard + Q&A with citations | ⚪ |
| F6 | Evals: classification / extraction / dedupe accuracy | ✅ v1: labeling guide, labeling tool, scorecard with a fabrication red line; numbers wait for F2 |
| + | MCP server | ⚪ |
| F7 | Distillation to a small local model (stretch) | ⚪ |

## Eval results

First run, November 2026 (F2 core; text read by Claude Sonnet 5.5, scans by Claude Opus 5.5):

| Set | Docs | Red line | Fabrications | Fully correct | Sent to review | Cost / doc | p50 |
|---|---|---|---|---|---|---|---|
| Real bills and receipts (private) | 19 | pass | 0 | **19/19** | 2/19 | $0.010 | 2.6 s |
| SROIE receipt scans (public) | 60 | pass | 11 | **48/60** | 60/60 | $0.014 | 3.7 s |
| Real set, read by Claude Haiku 5.5 | 19 | pass | 0 | **19/19** | 3/19 | $0.0006 | 4.2 s |
| SROIE, same answers checked with on-device OCR | 60 | pass | 1 | **48/60** | **17/60** | $0.014 | 3.7 s |

The real set has no scans, so both rows measure text reading. Haiku matched Sonnet at a
twelfth of the price of a read ($0.0006 against $0.0075), and needed no second read where
Sonnet's run needed two from Opus, so the whole run cost a seventeenth. Haiku now reads text
documents by default; scans stay with Opus, and a failed read or check still goes to a stronger
model. Haiku is less sure of itself (one more correct answer went to review), and its first
read took 84 s, a one-off; the rest took 2.5–5 s.

- **Red line:** a made-up company, amount or date that reaches the library without a person
  seeing it must be **0**. One case blocks the change. Every company, amount and date must be
  written in the document and quoted from it, and confidence must clear a threshold; anything
  else goes to review.
- **Fully correct:** right document type plus that type's key fields (bill: company, amount,
  due date; receipt: company, amount, payment date).
- **Real set:** 9 of the 19 are hard cases (two totals on one bill, a paid "tax invoice", a
  levy minus a part payment); all right. The 2 reviews were correct answers below the
  confidence threshold.
- **SROIE:** without text to check against, every scan went to review and none of the 11
  wrong values reached the library. Most "wrong" companies are a naming difference: SROIE
  labels the registered company ("Gerbang Alaf Restaurants Sdn Bhd"), our rules the brand
  people know ("McDonald's"); about 4 are real misreads.
- **SROIE with on-device OCR** (macOS Vision, free, never sent to the model; on by default,
  `llm.check_scans_with_ocr`): the same answers checked against the text recognised on each
  scan. 17 of 60 go to review instead of 60, and the red line holds: the one value not in the
  recognised text (the 1 under Fabrications) went to review. The 5 wrong answers that go into
  the library are SROIE label differences (registered name vs brand, a subtotal labelled as the
  total), not misreads. Only scans read from now on are checked this way: scans already waiting
  for review stay there.

All runs: [evals/results.md](evals/results.md). Label rules:
[evals/labeling-guide.md](evals/labeling-guide.md). Methodology: [evals/README.md](evals/README.md).

## Quick start

Requires Python 3.11+, [uv](https://docs.astral.sh/uv/), Node 22+.

```bash
# backend
cp config.example.toml config.toml   # set watched_folders
cp .env.example .env                  # set ANTHROPIC_API_KEY
uv sync --group dev
uv run paperclerk init
uv run paperclerk scan
uv run paperclerk extract             # read new documents with Claude (asks above $1)
uv run paperclerk serve               # http://127.0.0.1:8000/docs

# frontend (new terminal)
cd web
cp .env.example .env.local
npm install
npm run dev                           # http://localhost:3000: scan, read (shows the cost first), review at /review
```

Tests: `uv run pytest`

Evals (documents and labels live in the git-ignored `evals/data/`):

```bash
uv run python evals/label.py --labels evals/data/real/labels.jsonl     # label documents
uv run python evals/predict.py --labels evals/data/real/labels.jsonl   # F2 reads them ($)
uv run python evals/run_eval.py --labels evals/data/real/labels.jsonl \
    --predictions evals/data/real/predictions.jsonl                     # score
```

Reading documents (`paperclerk extract`) calls the model: it estimates the cost first and asks
above `confirm_above_usd` ($1 by default). `paperclerk review` lists what waits for you,
`paperclerk usage` what this month's calls cost.

## Privacy

- Real documents, the database, `config.toml` and `.env` are git-ignored.
- The agent can only touch files inside `watched_folders`; it never deletes.
- Gmail access is read-only.

## Roadmap

Full plan with per-stage checklists: [docs/roadmap.md](docs/roadmap.md).

- **Week 1** — finish F1 (PDF/DOCX, per-page text), F2 basics (LLM client, call log, extraction), F6 v1 (start labelling eval data, synthetic set)
- **Week 2** — finish F2 (review UI, background jobs, model routing, caching), first eval numbers
- **Week 3** — F4 organize agent with undo (hand-written vs LangGraph), safety and injection tests
- **Week 4** — F3 Gmail sync, cross-source dedupe, prompt-injection defense
- **Week 5** — F5 hybrid search (FTS5 + vectors), Q&A with citations, bills dashboard
- **Week 6** — MCP server, tune on eval results, Docker, hosted demo on synthetic data, demo video
- **Later** — F7 distillation (stretch)

## License

MIT
