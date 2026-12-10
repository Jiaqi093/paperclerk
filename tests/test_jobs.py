"""Background jobs: scans and reads run off the request thread, one at a time, with progress;
a read can be stopped; a busy API is waited out, not counted as a failed read. No API calls."""

from __future__ import annotations

import os
import time
from datetime import date
from pathlib import Path

import pytest

from paperclerk.config import LLMSettings, Settings
from paperclerk.core import PaperClerk
from paperclerk.core.jobs import CantStop, JobRunner, NoSuchJob
from paperclerk.db import connect, repo
from paperclerk.extract.schemas import DocType, ModelAnswer
from paperclerk.llm.base import LLMError, LLMResult, Usage

BILL = "Origin Energy\nAmount due $236.46\nNew charges due 05 Aug 2026"


def _answer() -> ModelAnswer:
    return ModelAnswer(
        doc_type=DocType.INVOICE, reasoning="a bill", vendor="Origin Energy", amount=236.46,
        currency="AUD", issue_date=None, due_date=date(2026, 8, 5), is_recurring=True,
        period="monthly", confidence=0.95,
        evidence={"vendor": "Origin Energy", "amount": "Amount due $236.46", "issue_date": None,
                  "due_date": "New charges due 05 Aug 2026"},
    )  # fmt: skip


class Model:
    """Each call pops the next outcome: an answer, an error kind ("busy", "api", ...), or a
    callable run first (to act mid-run). Records which model was asked."""

    def __init__(self, *outcomes, retry_after=None):
        self.outcomes, self.calls, self.retry_after = list(outcomes), [], retry_after

    def client_for(self, name):
        model = self

        class Client:
            def structured(self, **kw):
                model.calls.append(name)
                outcome = model.outcomes.pop(0) if model.outcomes else _answer()
                while callable(outcome):
                    outcome()
                    outcome = model.outcomes.pop(0) if model.outcomes else _answer()
                if isinstance(outcome, str):
                    raise LLMError(outcome, "no", model=name, retry_after=model.retry_after)
                return LLMResult(outcome, name, Usage(100, 50), 10, 0.01)

        return Client()


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    root = tmp_path / "inbox"
    root.mkdir()
    for i in range(3):
        (root / f"bill{i}.txt").write_text(f"{BILL}\nRef {i}", encoding="utf-8")
    return root


def _read(clerk: PaperClerk, n: int | None = None, **params) -> dict:
    """Params of a read of the first `n` documents due (as an estimate would show them)."""
    return {"doc_ids": clerk.due_documents(limit=n), **params}


def _clerk(folder: Path, model: Model, scan: bool = True) -> PaperClerk:
    settings = Settings(watched_folders=[folder], llm=LLMSettings(model="claude-haiku-5-5"))
    clerk = PaperClerk(settings, conn=connect(":memory:"), client_for=model.client_for)
    clerk._sleep = lambda s: None
    if scan:
        clerk.scan()
    return clerk


# --- the runner ---------------------------------------------------------------------------


def test_a_scan_job_reports_what_it_found_and_how_many_wait_to_be_read(folder):
    clerk = _clerk(folder, Model(), scan=False)
    runner = JobRunner(clerk)
    job = runner.submit("scan")
    assert job["status"] == "queued"
    assert runner.run_next() and not runner.run_next()
    job = runner.get(job["id"])
    assert job["status"] == "done" and job["finished_at"]
    assert (job["result"]["new"], job["result"]["files"], job["result"]["to_read"]) == (3, 3, 3)


def test_a_read_job_reads_only_as_many_as_agreed_with_progress_and_cost(folder):
    clerk = _clerk(folder, Model())
    runner = JobRunner(clerk)
    seen = []
    original = runner._progress

    def spy(job_id, done, total, current, cost):
        seen.append((done, total, current))
        original(job_id, done, total, current, cost)

    runner._progress = spy
    job = runner.submit("extract", _read(clerk, 2))
    runner.run_next()
    job = runner.get(job["id"])
    assert job["status"] == "done" and job["result"]["read"] == 2
    assert job["cost_usd"] == pytest.approx(0.02) and (job["done"], job["total"]) == (2, 2)
    assert seen[0] == (0, 2, "bill0.txt") and seen[-1] == (2, 2, None)
    assert len(repo.documents_to_extract(clerk.conn)) == 1  # the third waits


def test_jobs_run_one_at_a_time_oldest_first(folder):
    clerk = _clerk(folder, Model())
    runner = JobRunner(clerk)
    read = runner.submit("extract", _read(clerk))  # the 3 documents shown
    (folder / "new.txt").write_text(BILL + "\nRef new", encoding="utf-8")
    scan = runner.submit("scan")
    assert [j["id"] for j in runner.recent()][:2] == [read["id"], scan["id"]]
    runner.run_next()
    assert runner.get(read["id"])["result"]["read"] == 3
    assert runner.get(scan["id"])["status"] == "queued"
    runner.run_next()
    assert runner.get(scan["id"])["result"]["to_read"] == 1


def test_a_read_reads_only_the_documents_it_was_shown_not_ones_found_since(folder):
    clerk = _clerk(folder, Model())
    runner = JobRunner(clerk)
    scan = runner.submit("scan")  # queued before the read, finds a new file
    read = runner.submit("extract", _read(clerk))  # the estimate: these 3
    (folder / "new.txt").write_text(BILL + "\nRef new", encoding="utf-8")
    runner.run_next()
    assert runner.get(scan["id"])["result"]["new"] == 1
    runner.run_next()
    assert runner.get(read["id"])["result"]["read"] == 3
    assert len(repo.documents_to_extract(clerk.conn)) == 1  # the new one: not paid for


def test_only_one_read_at_a_time_and_only_from_an_estimate(folder):
    from paperclerk.core.jobs import ReadInProgress

    clerk = _clerk(folder, Model())
    runner = JobRunner(clerk)
    runner.submit("extract", _read(clerk))
    with pytest.raises(ReadInProgress):  # a double click, or the CLI meanwhile
        runner.submit("extract", _read(clerk))
    with pytest.raises(ReadInProgress):
        JobRunner(clerk, recover=False).run_inline("extract", _read(clerk))
    with pytest.raises(ValueError):
        runner.submit("extract", {"limit": 3})  # no document list


def test_a_read_stops_once_it_has_spent_what_it_may(folder):
    clerk = _clerk(folder, Model())
    r = clerk.classify_pending(max_usd=0.015)  # each read costs 0.01
    assert r.read == 2 and "the most this run may spend" in r.stopped
    assert len(repo.documents_to_extract(clerk.conn)) == 1


def test_the_cli_read_runs_as_a_job_the_app_can_see(folder):
    clerk = _clerk(folder, Model())
    job = JobRunner(clerk, recover=False).run_inline("extract", _read(clerk, 1))
    assert job["status"] == "done" and job["result"]["read"] == 1
    assert JobRunner(clerk).recent()[0]["id"] == job["id"]


def test_a_failed_progress_write_doesnt_fail_the_job(folder, monkeypatch):
    import sqlite3

    clerk = _clerk(folder, Model())
    runner = JobRunner(clerk)
    real = clerk.conn

    class Locked:
        """The connection, except that progress writes find the database locked."""

        def __getattr__(self, name):
            return getattr(real, name)

        def __enter__(self):
            return real.__enter__()

        def __exit__(self, *exc):
            return real.__exit__(*exc)

        def execute(self, sql, *a):
            if sql.startswith("UPDATE jobs SET done"):
                raise sqlite3.OperationalError("database is locked")
            return real.execute(sql, *a)

    job = runner.submit("extract", _read(clerk, 1))
    monkeypatch.setattr(clerk, "conn", Locked())
    runner.run_next()
    monkeypatch.setattr(clerk, "conn", real)
    assert runner.get(job["id"])["status"] == "done"


def test_a_running_read_stops_after_the_document_it_is_on(folder):
    model = Model()
    clerk = _clerk(folder, model)
    runner = JobRunner(clerk)
    job = runner.submit("extract", _read(clerk))
    model.outcomes = [lambda: runner.stop(job["id"]), _answer()]  # asked during the 1st read
    runner.run_next()
    job = runner.get(job["id"])
    assert job["status"] == "stopped" and job["result"]["read"] == 1
    assert repo.current_extraction(clerk.conn, 1) is not None  # the first one is stored


def test_a_queued_job_can_be_dropped_a_running_scan_cannot_be_stopped(folder):
    clerk = _clerk(folder, Model())
    runner = JobRunner(clerk)
    job = runner.stop(runner.submit("extract", _read(clerk, 1))["id"])
    assert job["status"] == "stopped" and not runner.run_next()
    scan = runner.submit("scan")
    clerk.conn.execute("UPDATE jobs SET status = 'running' WHERE id = ?", (scan["id"],))
    with pytest.raises(CantStop):
        runner.stop(scan["id"])
    with pytest.raises(NoSuchJob):
        runner.get(999)


def test_jobs_left_unfinished_by_the_last_process_show_as_interrupted(folder):
    clerk = _clerk(folder, Model())
    runner = JobRunner(clerk)
    running = runner.submit("extract", _read(clerk, 1))["id"]
    queued = runner.submit("scan")["id"]
    elsewhere = runner.submit("scan")["id"]
    clerk.conn.execute("UPDATE jobs SET status = 'running', pid = 999999 WHERE id = ?", (running,))
    # a CLI read in another live process (our parent stands in for it) is left alone
    clerk.conn.execute(
        "UPDATE jobs SET status = 'running', pid = ? WHERE id = ?", (os.getppid(), elsewhere)
    )
    again = JobRunner(clerk)  # the process started again
    assert {again.get(running)["status"], again.get(queued)["status"]} == {"interrupted"}
    assert again.get(elsewhere)["status"] == "running"
    assert not again.run_next()


def test_a_failing_job_is_marked_failed_and_the_next_still_runs(folder, monkeypatch):
    clerk = _clerk(folder, Model(), scan=False)
    runner = JobRunner(clerk)

    def broken(**kw):
        raise RuntimeError("disk gone")

    monkeypatch.setattr(clerk, "scan", broken)
    first, second = runner.submit("scan"), runner.submit("extract", _read(clerk, 1))
    runner.run_next()
    assert runner.get(first["id"])["status"] == "failed"
    assert "disk gone" in runner.get(first["id"])["error"]
    runner.run_next()
    assert runner.get(second["id"])["status"] == "done"


def test_the_worker_thread_runs_jobs_on_its_own(folder):
    clerk = _clerk(folder, Model(), scan=False)
    runner = JobRunner(clerk)
    runner.start()
    try:
        job = runner.submit("scan")
        deadline = time.monotonic() + 10
        while runner.get(job["id"])["status"] != "done" and time.monotonic() < deadline:
            time.sleep(0.05)
        assert runner.get(job["id"])["status"] == "done"
    finally:
        runner.close()


# --- a busy API ---------------------------------------------------------------------------


def test_a_busy_api_is_waited_out_on_the_same_model_not_a_failed_read(folder):
    model = Model("busy", "busy", _answer(), retry_after=12)
    clerk = _clerk(folder, model)
    waited = []
    clerk._sleep = waited.append
    r = clerk.classify_pending(limit=1)
    assert (r.read, r.accepted, r.failed, r.stopped) == (1, 1, 0, None)
    assert model.calls == ["claude-haiku-5-5"] * 3  # never the stronger, dearer model
    assert sum(waited) == pytest.approx(24)  # 12 s twice, as the API asked
    assert clerk.conn.execute("SELECT COUNT(*) FROM extraction_failures").fetchone()[0] == 0


def test_without_a_retry_after_the_wait_doubles_up_to_a_minute(folder):
    model = Model(*["busy"] * 5, _answer())
    clerk = _clerk(folder, model)
    waited = []
    clerk._sleep = waited.append
    clerk.classify_pending(limit=1)
    # 5, 10, 20, 40, 60 seconds (in half-second steps)
    assert sum(waited) == pytest.approx(5 + 10 + 20 + 40 + 60)


def test_a_zero_retry_after_still_waits(folder):
    model = Model("busy", _answer(), retry_after=0)
    clerk = _clerk(folder, model)
    waited = []
    clerk._sleep = waited.append
    clerk.classify_pending(limit=1)
    assert sum(waited) == pytest.approx(5)  # the backoff, not six calls in a row


def test_a_long_busy_spell_stops_the_run_and_leaves_the_rest_for_later(folder):
    clerk = _clerk(folder, Model(*["busy"] * 6))
    r = clerk.classify_pending()
    assert r.stopped and "busy" in r.stopped and (r.read, r.failed) == (0, 0)
    assert len(repo.documents_to_extract(clerk.conn)) == 3  # nothing counted against them
    assert repo.review_queue(clerk.conn) == []


def test_stopping_while_waiting_for_a_busy_api(folder):
    clerk = _clerk(folder, Model("busy"))
    asked = []

    def stop():
        asked.append(1)
        return len(asked) > 1  # yes, once the wait has begun

    r = clerk.classify_pending(should_stop=stop)
    assert r.stopped == "stopped by you" and r.read == 0


def test_a_busy_second_read_keeps_the_first_answer(folder):
    first = _answer().model_copy(update={"amount": 999.0})  # not in the document: problem
    clerk = _clerk(folder, Model(first, "busy"))
    r = clerk.classify_pending(limit=1)
    assert (r.read, r.review, r.failed) == (1, 1, 0)


# --- the API ------------------------------------------------------------------------------


@pytest.fixture
def api(folder, tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from paperclerk.api.app import create_app

    settings = Settings(
        watched_folders=[folder], db_path=tmp_path / "t.db",
        llm=LLMSettings(model="claude-haiku-5-5", confirm_above_usd=0.0),
    )  # fmt: skip
    app = create_app(settings, run_jobs=False)
    app.state.clerk._client_for = Model().client_for
    return TestClient(app, base_url="http://localhost"), app.state.jobs


def test_api_scan_then_read_with_the_cost_confirmed(api):
    client, runner = api
    job = client.post("/api/jobs", json={"kind": "scan"})
    assert job.status_code == 201 and job.json()["status"] == "queued"
    runner.run_next()
    assert client.get(f"/api/jobs/{job.json()['id']}").json()["result"]["to_read"] == 3

    est = client.get("/api/extract/estimate").json()
    assert est["count"] == 3 and est["needs_confirm"]  # confirm_above_usd is 0 here
    shown = {"kind": "extract", "count": 2, "approved_usd": est["usd"]}
    assert len(est["doc_ids"]) == 3
    assert client.post("/api/jobs", json={"kind": "extract"}).status_code == 422
    unconfirmed = client.post("/api/jobs", json=shown)
    assert unconfirmed.status_code == 409 and "confirm" in unconfirmed.json()["detail"]
    cheaper = client.post("/api/jobs", json={**shown, "approved_usd": 0, "confirmed": True})
    assert cheaper.status_code == 409 and "more than" in cheaper.json()["detail"]
    read = client.post("/api/jobs", json={**shown, "confirmed": True})
    assert read.status_code == 201 and len(read.json()["params"]["doc_ids"]) == 2
    again = client.post("/api/jobs", json={**shown, "confirmed": True})  # a double click
    assert again.status_code == 409
    runner.run_next()
    done = client.get(f"/api/jobs/{read.json()['id']}").json()
    assert done["status"] == "done" and done["result"]["read"] == 2
    assert [j["id"] for j in client.get("/api/jobs").json()][0] == read.json()["id"]


def test_api_nothing_to_read_and_stopping(api):
    client, runner = api
    nothing = {"kind": "extract", "count": 1, "approved_usd": 1.0}
    assert client.post("/api/jobs", json=nothing).status_code == 422
    scan = client.post("/api/jobs", json={"kind": "scan"}).json()
    stopped = client.post(f"/api/jobs/{scan['id']}/stop").json()
    assert stopped["status"] == "stopped"  # still queued: dropped
    assert client.post("/api/jobs/999/stop").status_code == 404
    assert client.get("/api/jobs/999").status_code == 404
    assert client.post("/api/jobs", json={"kind": "delete"}).status_code == 422


def test_an_interrupted_cli_read_doesnt_block_the_next(folder):
    def ctrl_c():
        raise KeyboardInterrupt

    clerk = _clerk(folder, Model(ctrl_c))
    with pytest.raises(KeyboardInterrupt):
        JobRunner(clerk, recover=False).run_inline("extract", _read(clerk))
    assert JobRunner(clerk, recover=False).recent()[0]["status"] == "interrupted"
    # and one killed outright (its row still "running", its process gone) doesn't either
    clerk.conn.execute(
        "INSERT INTO jobs (kind, status, params_json, pid, created_at) "
        "VALUES ('extract', 'running', '{}', 999999, 'x')"
    )
    clerk.conn.commit()
    job = JobRunner(clerk, recover=False).run_inline("extract", _read(clerk, 1))
    assert job["status"] == "done"


def test_api_reads_the_documents_named_in_the_estimate(api, folder):
    client, runner = api
    client.post("/api/jobs", json={"kind": "scan"})
    runner.run_next()
    est = client.get("/api/extract/estimate").json()
    picked = est["doc_ids"][1:]  # e.g. the oldest was read or removed meanwhile
    read = client.post("/api/jobs", json={
        "kind": "extract", "count": len(picked), "doc_ids": picked,
        "approved_usd": est["usd"], "confirmed": True,
    })  # fmt: skip
    assert read.json()["params"]["doc_ids"] == picked


def test_progress_says_since_when_the_job_is_on_its_current_file(folder):
    clerk = _clerk(folder, Model())
    runner = JobRunner(clerk)
    job = runner.submit("extract", _read(clerk))
    clerk.conn.execute("UPDATE jobs SET status = 'running' WHERE id = ?", (job["id"],))
    runner._progress(job["id"], 0, 3, "bill0.txt", 0.0)
    since = runner.get(job["id"])["current_since"]
    clerk.conn.execute("UPDATE jobs SET current_since = 'earlier' WHERE id = ?", (job["id"],))
    runner._progress(job["id"], 0, 3, "bill0.txt", 0.0)  # same file: the clock keeps running
    assert since and runner.get(job["id"])["current_since"] == "earlier"
    runner._progress(job["id"], 1, 3, "bill1.txt", 0.01)  # the next file: from now
    assert runner.get(job["id"])["current_since"] != "earlier"
    runner._finish(job["id"], "done", {"cost_usd": 0.03}, None)
    assert runner.get(job["id"])["current_since"] is None
