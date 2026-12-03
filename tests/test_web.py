from fastapi.testclient import TestClient

from yamlo import db, tasks
from yamlo.web import create_app


def test_status_and_page(settings):
    client = TestClient(create_app(settings))
    r = client.get("/api/v1/status")
    assert r.status_code == 200
    body = r.json()
    assert body["library"] == {"ok": True, "albums": 3, "items": 12, "error": None}
    assert body["tasks"] == {}
    page = client.get("/")
    assert page.status_code == 200 and "Albums" in page.text and ">3<" in page.text


def test_healthz_needs_no_library(settings, tmp_path):
    broken = settings.__class__(**{**settings.__dict__, "beets_library": tmp_path / "missing.db"})
    client = TestClient(create_app(broken))
    assert client.get("/healthz").text == "ok"
    assert client.get("/api/v1/status").json()["library"]["error"] == "not found"


def test_task_counts_show(settings):
    client = TestClient(create_app(settings))
    tasks.enqueue(db.open_db(settings.app_db), "noop")
    assert client.get("/api/v1/status").json()["tasks"] == {"queued": 1}


def test_openapi(settings):
    client = TestClient(create_app(settings))
    spec = client.get("/api/v1/openapi.json").json()
    assert "/api/v1/status" in spec["paths"]
