from __future__ import annotations

import sqlite3
from importlib import resources
from pathlib import Path

MEMORY = ":memory:"

# Schema changes applied on top of schema.sql, in order. Entry i (a tuple of statements) moves
# `PRAGMA user_version` from i to i + 1. Append only: never edit or reorder an entry that has
# shipped, because existing databases have already applied it.
MIGRATIONS: tuple[tuple[str, ...], ...] = (
    # 1: outcome of the last parse of a document's content ('ok' / 'unsupported' / 'failed';
    #    NULL = never recorded), so content is re-parsed once its parser lands.
    ("ALTER TABLE documents ADD COLUMN parse_status TEXT",),
    # 2: where each document currently lives on disk. One content (document) can sit at many
    #    paths, and one path can hold different content over time, so paths get their own table
    #    keyed by path. documents.path is no longer maintained for local files.
    (
        """CREATE TABLE document_paths (
            path        TEXT    PRIMARY KEY,
            document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
            mtime       REAL    NOT NULL,          -- for incremental rescans
            size_bytes  INTEGER NOT NULL,
            seen_at     TEXT    NOT NULL DEFAULT (datetime('now'))
        )""",
        "CREATE INDEX idx_document_paths_document ON document_paths(document_id)",
        # Carry over current local paths. If older code left several rows on one path, the
        # newest row wins; older ones keep their content and history but no path.
        """INSERT OR IGNORE INTO document_paths (path, document_id, mtime, size_bytes)
           SELECT path, id, COALESCE(mtime, 0), COALESCE(size_bytes, 0) FROM documents
           WHERE source = 'local' AND path IS NOT NULL ORDER BY id DESC""",
    ),
    # 3: text per page, with a per-page vision flag, replacing documents.text. Pages let
    #    answers cite a page and let F2 send only scanned pages to the vision model; a
    #    document's full text is its pages joined (repo.document_text). Existing text becomes
    #    page 1; images (no text layer) are flagged for vision.
    (
        """CREATE TABLE document_pages (
            document_id  INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
            page_no      INTEGER NOT NULL CHECK (page_no >= 1),
            text         TEXT    NOT NULL,
            needs_vision INTEGER NOT NULL DEFAULT 0 CHECK (needs_vision IN (0, 1)),
            PRIMARY KEY (document_id, page_no)
        )""",
        """INSERT INTO document_pages (document_id, page_no, text, needs_vision)
           SELECT id, 1, COALESCE(text, ''), COALESCE(mime_type LIKE 'image/%', 0) FROM documents
           WHERE text IS NOT NULL OR parse_status = 'ok'""",
        "ALTER TABLE documents DROP COLUMN text",
    ),
    # 4: why the last parse failed, in words a user can act on ("password protected"), so
    #    the UI can show it. NULL unless parse_status is 'failed'.
    ("ALTER TABLE documents ADD COLUMN parse_error TEXT",),
    # 5: version of the parser that produced the outcome (Parser.version; NULL = 0, i.e.
    #    before versions existed), so bumping a parser's version re-parses its file type.
    ("ALTER TABLE documents ADD COLUMN parser_version INTEGER",),
    # 6: F2 results. Every read of a document is kept (history); the current answer is the
    #    newest one the user verified, else the newest one not made stale by a change in the
    #    document's text. A read that got no answer goes to extraction_failures: a document is
    #    tried again once on the next run, then left for review.
    (
        "ALTER TABLE extractions ADD COLUMN prompt_version TEXT",
        "ALTER TABLE extractions ADD COLUMN evidence_json TEXT",
        # JSON list of reasons the document needs review; [] when it entered the library.
        "ALTER TABLE extractions ADD COLUMN review_reasons TEXT NOT NULL DEFAULT '[]'",
        # The document's text changed after this read (a newer parser), so its checks no
        # longer hold. Never set on a row the user verified.
        "ALTER TABLE extractions ADD COLUMN stale INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE extractions ADD COLUMN cost_usd REAL",
        """CREATE TABLE extraction_failures (
            id             INTEGER PRIMARY KEY,
            document_id    INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
            model          TEXT    NOT NULL,       -- the model meant for the document
            prompt_version TEXT    NOT NULL,
            error          TEXT    NOT NULL,       -- the last attempt's error
            cost_usd       REAL,                   -- what the failed attempts cost
            stale          INTEGER NOT NULL DEFAULT 0,  -- of text the document no longer has
            created_at     TEXT    NOT NULL DEFAULT (datetime('now'))
        )""",
        "CREATE INDEX idx_extraction_failures_document ON extraction_failures(document_id)",
        # Answers from before these checks existed were never checked: read them again.
        "UPDATE extractions SET stale = 1 WHERE human_verified = 0",
    ),
    # 7: every model call with what it cost (usage summary, monthly budget), and reads kept
    #    for reuse: the same content, pages, prompt version, models and effort are never paid
    #    for twice (extract/cache.py).
    (
        """CREATE TABLE llm_calls (
            id                 INTEGER PRIMARY KEY,
            document_id        INTEGER REFERENCES documents(id) ON DELETE SET NULL,
            purpose            TEXT    NOT NULL,   -- read / retry / stronger model / second read
            asked_model        TEXT    NOT NULL,
            model              TEXT,               -- as the API reported it
            prompt_version     TEXT,
            input_tokens       INTEGER,
            output_tokens      INTEGER,
            cache_read_tokens  INTEGER,
            cache_write_tokens INTEGER,
            latency_ms         INTEGER,
            cost_usd           REAL,
            error              TEXT,               -- NULL: the call gave an answer
            created_at         TEXT    NOT NULL
        )""",
        "CREATE INDEX idx_llm_calls_created ON llm_calls(created_at)",
        """CREATE TABLE extraction_cache (
            key         TEXT PRIMARY KEY,
            result_json TEXT NOT NULL,
            created_at  TEXT NOT NULL
        )""",
    ),
    # 8: the effort each call ran at (NULL: the model's default), so the cost estimate learns
    #    from calls made the way the next run will be.
    ("ALTER TABLE llm_calls ADD COLUMN effort TEXT",),
    # 9: text recognised on the device from scanned pages (ingest/ocr.py), kept apart from the
    #    document's own text.
    ("ALTER TABLE document_pages ADD COLUMN ocr_text TEXT NOT NULL DEFAULT ''",),
    # 10: F2 review. A person's answer is a row of its own (human_verified = 1), so the model's
    #     answer stays as it was; based_on is the answer they had in front of them (NULL: they
    #     filled in a document the model gave no answer for).
    ("ALTER TABLE extractions ADD COLUMN based_on INTEGER REFERENCES extractions(id)",),
    # 11: background jobs (core/jobs.py): a scan or a read run in the API process, one at a
    #     time, with its progress and result. A job still queued or running when the process
    #     stopped is marked interrupted at the next start.
    (
        """CREATE TABLE jobs (
            id             INTEGER PRIMARY KEY,
            kind           TEXT    NOT NULL CHECK (kind IN ('scan', 'extract')),
            status         TEXT    NOT NULL CHECK (status IN
                               ('queued', 'running', 'done', 'failed', 'stopped', 'interrupted')),
            params_json    TEXT    NOT NULL DEFAULT '{}',
            done           INTEGER NOT NULL DEFAULT 0,   -- files or documents dealt with
            total          INTEGER,                      -- NULL: not known (a scan)
            current        TEXT,                         -- the file being worked on
            cost_usd       REAL,
            result_json    TEXT,
            error          TEXT,
            stop_requested INTEGER NOT NULL DEFAULT 0,
            pid            INTEGER,                      -- the process running it
            created_at     TEXT    NOT NULL,
            started_at     TEXT,
            finished_at    TEXT
        )""",
        "CREATE INDEX idx_jobs_status ON jobs(status, id)",
    ),
    # 12: when the job started on its current file, so the page can say how long a read has
    #     been waiting for the model ("waiting for Claude 45 s"), even after a reload.
    ("ALTER TABLE jobs ADD COLUMN current_since TEXT",),
)


def connect(db_path: str | Path) -> sqlite3.Connection:
    """Open a SQLite connection with sensible defaults. ':memory:' is allowed."""
    target = MEMORY
    if str(db_path) != MEMORY:
        p = Path(db_path).expanduser()
        p.parent.mkdir(parents=True, exist_ok=True)
        target = str(p)
    conn = sqlite3.connect(target, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


# ALTER TABLE ... DROP COLUMN (migration 3) needs SQLite 3.35.
MIN_SQLITE = (3, 35, 0)


def init_db(conn: sqlite3.Connection) -> None:
    """Create tables if they don't exist, then apply pending migrations. Safe on every startup."""
    if sqlite3.sqlite_version_info < MIN_SQLITE:
        raise RuntimeError(
            f"paperclerk needs SQLite {'.'.join(map(str, MIN_SQLITE))}+, "
            f"but Python is linked against {sqlite3.sqlite_version}"
        )
    schema = resources.files("paperclerk.db").joinpath("schema.sql").read_text(encoding="utf-8")
    conn.executescript(schema)
    migrate(conn)


def migrate(conn: sqlite3.Connection) -> None:
    """Apply pending MIGRATIONS, one transaction each.

    Safe when several processes (CLI, API server) open the same database at once: each step
    takes the write lock first (BEGIN IMMEDIATE) and re-reads the version under it, so a
    migration another process already applied is skipped instead of run twice.
    """
    while True:
        conn.execute("BEGIN IMMEDIATE")
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version >= len(MIGRATIONS):
                conn.execute("COMMIT")
                return
            for statement in MIGRATIONS[version]:
                conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {version + 1}")
            conn.execute("COMMIT")
        except BaseException:
            # Don't let a failing ROLLBACK (e.g. SQLite already rolled back on an I/O error)
            # hide the error that caused it.
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
