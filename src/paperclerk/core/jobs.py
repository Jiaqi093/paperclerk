"""Background jobs: a scan or a read (model calls, costs money) runs off the request thread, in
the API process, one at a time; others wait their turn. The page asks for a job's progress.

Jobs are rows in `jobs`, so their history survives a restart, and one still queued or running
when the process stopped shows as interrupted, not lost. What a read stored is kept: each
document is stored as it's read, so the next read picks up the rest.

A read can be stopped: the document being read is finished first, then the job stops. A scan
can't (stopping part way would leave unvisited files looking deleted); it's free and quick.

A read costs money, so it reads exactly the documents whose cost the person was shown (their
ids are kept with the job), never more than it may spend, and only one read is queued or
running at a time across processes: the app and `paperclerk extract` never pay twice for the
same document.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any

log = logging.getLogger(__name__)

KINDS = ("scan", "extract")
ACTIVE = ("queued", "running")
PROGRESS_EVERY_S = 0.5  # at most this often a progress write (a scan moves fast)


class NoSuchJob(LookupError):
    pass


class CantStop(RuntimeError):
    pass


class ReadInProgress(RuntimeError):
    """Another read is queued or running (here or in another process)."""


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class JobRunner:
    """Runs the queued jobs of one PaperClerk, oldest first, on a thread of its own."""

    def __init__(self, clerk: Any, *, recover: bool = True) -> None:
        """`recover`: this process runs the queue (the API): jobs queued or running in a process
        that's gone are marked interrupted. The CLI runs only its own job and passes False."""
        self.clerk = clerk
        self._wake = threading.Condition()
        self._closed = False
        self._thread: threading.Thread | None = None
        if recover:
            with clerk._db_lock:
                rows = clerk.conn.execute(
                    "SELECT id, status, pid FROM jobs WHERE status IN ('queued', 'running')"
                ).fetchall()
                # Queued jobs belonged to the queue of a process that's gone; a running one
                # may be another live process's (paperclerk extract): leave that alone.
                gone = [r["id"] for r in rows if r["status"] == "queued" or not _alive(r["pid"])]
                clerk.conn.executemany(
                    "UPDATE jobs SET status = 'interrupted', finished_at = ? WHERE id = ?",
                    [(_now(), i) for i in gone],
                )
                clerk.conn.commit()

    # ---- the API's side ---------------------------------------------------------------------
    def submit(self, kind: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Queue a job. A read needs `doc_ids` (the documents whose cost was shown) and is
        refused while another read is queued or running (ReadInProgress)."""
        job_id = self._insert(kind, params or {}, "queued")
        with self._wake:
            self._wake.notify()
        return self.get(job_id)

    def run_inline(self, kind: str, params: dict[str, Any]) -> dict[str, Any]:
        """Run a job in this thread, now, outside the queue (the CLI), recorded like any other
        so the app sees it running and won't start a read of its own meanwhile."""
        job_id = self._insert(kind, params, "running")
        try:
            self._run(job_id, kind, params)
        except BaseException:  # Ctrl+C: the row mustn't stay "running" and block other reads
            self._finish(job_id, "interrupted", None, "stopped (the command was interrupted)")
            raise
        return self.get(job_id)

    def _insert(self, kind: str, params: dict[str, Any], status: str) -> int:
        if kind not in KINDS:
            raise ValueError(f"unknown job kind: {kind}")
        if kind == "extract" and not isinstance(params.get("doc_ids"), list):
            raise ValueError("a read says which documents it reads (doc_ids)")
        conn = self.clerk.conn
        with self.clerk._db_lock:
            # Checked and written in one write transaction: two processes can't both pass.
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            try:
                # A read whose process is gone (killed, crashed) blocks nothing.
                for r in conn.execute("SELECT id, pid FROM jobs WHERE status = 'running'"):
                    if r["pid"] != os.getpid() and not _alive(r["pid"]):
                        conn.execute(
                            "UPDATE jobs SET status = 'interrupted', finished_at = ? WHERE id = ?",
                            (_now(), r["id"]),
                        )
                if (
                    kind == "extract"
                    and conn.execute(
                        "SELECT 1 FROM jobs WHERE kind = 'extract' "
                        "AND status IN ('queued', 'running')"
                    ).fetchone()
                ):
                    raise ReadInProgress("documents are already being read, or queued to be")
                cur = conn.execute(
                    "INSERT INTO jobs (kind, status, params_json, pid, created_at, started_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (kind, status, json.dumps(params), os.getpid() if status == "running"
                     else None, _now(), _now() if status == "running" else None),
                )  # fmt: skip
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            return int(cur.lastrowid)

    def get(self, job_id: int) -> dict[str, Any]:
        with self.clerk._db_lock:
            row = self.clerk.conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise NoSuchJob(job_id)
        return _out(row)

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        """Unfinished jobs first (oldest first, as they'll run), then the latest finished."""
        with self.clerk._db_lock:
            rows = self.clerk.conn.execute(
                "SELECT * FROM jobs ORDER BY status IN ('queued', 'running') DESC, "
                "CASE WHEN status IN ('queued', 'running') THEN id ELSE -id END LIMIT ?",
                (limit,),
            ).fetchall()
        return [_out(r) for r in rows]

    def stop(self, job_id: int) -> dict[str, Any]:
        """A queued job is dropped; a running read stops after the document it's on."""
        with self.clerk._db_lock:  # one step: the worker can't start it in between
            job = self.get(job_id)
            if job["status"] not in ACTIVE:
                return job  # already over
            if job["kind"] == "scan" and job["status"] == "running":
                raise CantStop(
                    "a scan can't be stopped part way; it's free and finishes on its own"
                )
            self.clerk.conn.execute(
                "UPDATE jobs SET stop_requested = 1, "
                "status = CASE status WHEN 'queued' THEN 'stopped' ELSE status END, "
                "finished_at = CASE status WHEN 'queued' THEN ? ELSE finished_at END "
                "WHERE id = ?",
                (_now(), job_id),
            )
            self.clerk.conn.commit()
        return self.get(job_id)

    # ---- the worker's side ------------------------------------------------------------------
    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="paperclerk-jobs", daemon=True)
        self._thread.start()

    def close(self, timeout: float = 30.0) -> None:
        """Stop the worker: a read stops after the document it's on (a model call may take a
        while; one still running when the process exits isn't in the call log)."""
        with self._wake:
            self._closed = True
            self._wake.notify()
        if self._thread is not None:
            self._thread.join(timeout)

    def _loop(self) -> None:
        while not self._closed:
            try:
                ran = self.run_next()
            except Exception:  # never let the worker die: the next job still runs
                log.exception("job runner")
                ran = False
            if not ran:
                with self._wake:
                    if not self._closed:
                        self._wake.wait(timeout=1.0)

    def run_next(self) -> bool:
        """Run the oldest queued job to its end. False: nothing was queued."""
        with self.clerk._db_lock:
            row = self.clerk.conn.execute(
                "SELECT * FROM jobs WHERE status = 'queued' ORDER BY id LIMIT 1"
            ).fetchone()
            if row is None:
                return False
            self.clerk.conn.execute(
                "UPDATE jobs SET status = 'running', started_at = ?, pid = ? WHERE id = ?",
                (_now(), os.getpid(), row["id"]),
            )
            self.clerk.conn.commit()
        self._run(row["id"], row["kind"], json.loads(row["params_json"]))
        return True

    def _run(self, job_id: int, kind: str, params: dict[str, Any]) -> None:
        try:
            if kind == "scan":
                status, result = "done", self._scan(job_id)
            else:
                status, result = self._extract(job_id, params)
        except Exception as e:
            log.exception("job %s failed", job_id)
            self._finish(job_id, "failed", None, f"{type(e).__name__}: {e}"[:300])
        else:
            self._finish(job_id, status, result, None)

    def _scan(self, job_id: int) -> dict[str, Any]:
        from paperclerk.db import repo

        files = 0
        last = 0.0

        def progress(_result: Any, path: str) -> None:
            nonlocal files, last
            files += 1
            if time.monotonic() - last >= PROGRESS_EVERY_S:
                last = time.monotonic()
                self._progress(job_id, files, None, path, None)

        r = self.clerk.scan(progress=progress)
        self._progress(job_id, files, None, None, None)  # the last count, not the last written
        out = asdict(r)
        out["files"] = files
        with self.clerk._db_lock:
            # For the page's "N new documents to read" after a scan: reading costs, so it asks.
            out["to_read"] = len(repo.documents_to_extract(self.clerk.conn))
        return out

    def _extract(self, job_id: int, params: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        from paperclerk.core.service import STOPPED_BY_YOU

        def progress(r: Any, done: int, total: int, name: str) -> None:
            self._progress(job_id, done, total, name or None, r.cost_usd)

        def should_stop() -> bool:
            with self.clerk._db_lock:
                row = self.clerk.conn.execute(
                    "SELECT stop_requested FROM jobs WHERE id = ?", (job_id,)
                ).fetchone()
            return bool(row and row["stop_requested"]) or self._closed

        r = self.clerk.classify_pending(
            doc_ids=params["doc_ids"], max_usd=params.get("max_usd"),
            progress=progress, should_stop=should_stop,
        )  # fmt: skip
        if r.stopped == STOPPED_BY_YOU:
            status = "interrupted" if self._closed else "stopped"
        else:
            status = "done"
        return status, asdict(r)

    def _progress(
        self, job_id: int, done: int, total: int | None, current: str | None, cost: float | None
    ) -> None:
        """Progress is for show: a write that fails (database busy) is skipped, never the job."""
        with self.clerk._db_lock:
            try:
                # current_since moves on only when the job moved on (CASE sees the old row).
                self.clerk.conn.execute(
                    "UPDATE jobs SET current_since = CASE WHEN done = ? AND current IS ? "
                    "THEN current_since ELSE ? END, "
                    "done = ?, total = COALESCE(?, total), current = ?, "
                    "cost_usd = COALESCE(?, cost_usd) WHERE id = ?",
                    (done, current, _now(), done, total, current, cost, job_id),
                )
                self.clerk.conn.commit()
            except sqlite3.Error:
                if self.clerk.conn.in_transaction:
                    self.clerk.conn.rollback()
                log.warning("couldn't record progress of job %s", job_id, exc_info=True)

    def _finish(
        self, job_id: int, status: str, result: dict[str, Any] | None, error: str | None
    ) -> None:
        cost = result.get("cost_usd") if result else None
        with self.clerk._db_lock:
            self.clerk.conn.execute(
                "UPDATE jobs SET status = ?, result_json = ?, error = ?, current = NULL, "
                "current_since = NULL, "
                "cost_usd = COALESCE(?, cost_usd), finished_at = ? WHERE id = ?",
                (status, json.dumps(result) if result is not None else None, error, cost, _now(),
                 job_id),
            )  # fmt: skip
            self.clerk.conn.commit()


def _alive(pid: int | None) -> bool:
    if pid is None:
        return False
    if pid == os.getpid():
        return False  # this process just started: whatever it ran before is gone
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _out(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "kind": row["kind"],
        "status": row["status"],
        "params": json.loads(row["params_json"]),
        "done": row["done"],
        "total": row["total"],
        "current": row["current"],
        "current_since": row["current_since"] if row["current"] else None,
        "cost_usd": row["cost_usd"],
        "result": json.loads(row["result_json"]) if row["result_json"] else None,
        "error": row["error"],
        "stop_requested": bool(row["stop_requested"]),
        "created_at": row["created_at"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
    }
