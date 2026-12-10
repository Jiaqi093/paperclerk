import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from paperclerk.api.app import create_app  # noqa: E402
from paperclerk.config import Settings  # noqa: E402


def test_health_and_scan(inbox, tmp_path):
    settings = Settings(watched_folders=[inbox], db_path=tmp_path / "t.db")
    app = create_app(settings, run_jobs=False)
    client = TestClient(app, base_url="http://localhost")

    assert client.get("/api/health").json()["status"] == "ok"
    job = client.post("/api/jobs", json={"kind": "scan"}).json()
    app.state.jobs.run_next()
    scan = client.get(f"/api/jobs/{job['id']}").json()["result"]
    assert (scan["new"], scan["removed"], scan["failed"], scan["reasons"]) == (2, 0, [], {})
    docs = client.get("/api/documents").json()
    assert len(docs) == 2
    assert {(d["parse_status"], d["parse_error"]) for d in docs} == {("ok", None)}
    assert sorted(d["needs_vision"] for d in docs) == [False, True]  # note.txt, receipt.png
