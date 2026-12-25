"""The Queue page and its API: what it shows, each action, who is recorded,
and requests from another site refused."""

import json
import sqlite3
from dataclasses import replace

from fastapi.testclient import TestClient
from test_pipeline import settings_for

from yamlo import artist_task, db, tasks
from yamlo.web import create_app

ME = {"x-authentik-username": "alice"}


def setup(tmp_path):
    s = settings_for(tmp_path, beets_library=None)
    (tmp_path / "music").mkdir()
    conn = db.open_db(s.app_db)
    for name, status, size in (("Small", "queued", 10), ("Big", "queued", 900), ("Broken", "stopped:decode", 5),
                               ("Done", "imported", 1)):  # fmt: skip
        note = "2 files failed" if status.startswith("stopped") else ""
        conn.execute("INSERT INTO artists (name, status, size_bytes, note, updated) VALUES (?, ?, ?, ?, ?)",
                     (name, status, size, note, db.now()))  # fmt: skip
    state = tmp_path / "work" / "Broken"
    state.mkdir(parents=True)
    (state / "decode.tsv").write_text(
        f"path\tsize\tcodec\tverdict\terror\n{tmp_path}/music/Broken/a/01.flac\t9\tflac\tstop\tlost sync\n"
    )
    return s, conn, TestClient(create_app(s))


def test_the_page_shows_each_group(tmp_path):
    s, conn, client = setup(tmp_path)
    page = client.get("/queue", headers=ME)
    assert page.status_code == 200
    for text in ("Small", "Big", "Broken", "Broken/a/01.flac", "lost sync", "Done", "alice", "Loop: <b>off</b>"):
        assert text in page.text, text
    q = client.get("/api/v1/queue").json()
    assert [a["name"] for a in q["queued"]] == ["Small", "Big"]
    assert q["counts"] == {"imported": 1, "queued": 2, "stopped": 1}
    assert q["stopped"][0]["decode_stops"][0]["path"] == "Broken/a/01.flac"


def test_run_records_who_and_refuses_a_second(tmp_path):
    s, conn, client = setup(tmp_path)
    r = client.post("/api/v1/artists/Small/run", json={}, headers=ME)
    assert r.status_code == 200
    t = tasks.get(conn, r.json()["task"])
    assert (t["kind"], t["who"], json.loads(t["args"])) == ("artist", "alice", {"artist": "Small"})
    assert client.post("/api/v1/artists/Small/run", json={}, headers=ME).status_code == 409
    assert client.post("/api/v1/artists/Small/run", json={"plan": True}, headers=ME).status_code == 200
    assert client.post("/api/v1/artists/Nobody/run", json={}, headers=ME).status_code == 404


def test_another_sites_request_is_refused(tmp_path):
    s, conn, client = setup(tmp_path)
    # a form posted from another site: no JSON, another origin
    r = client.post("/api/v1/scan", content="x", headers={**ME, "content-type": "text/plain",
                                                           "origin": "https://evil.example"})  # fmt: skip
    assert r.status_code == 403
    # no origin and no JSON (an old browser's form post)
    r = client.post("/api/v1/scan", content="x", headers={**ME, "content-type": "application/x-www-form-urlencoded"})
    assert r.status_code == 403
    # even JSON from another origin
    r = client.post("/api/v1/scan", json={}, headers={**ME, "origin": "https://evil.example"})
    assert r.status_code == 403
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
    # the page itself
    r = client.post("/api/v1/scan", json={}, headers={**ME, "origin": "http://testserver"})
    assert r.status_code == 200
    assert client.post("/api/v1/scan", json={}, headers=ME).status_code == 409  # one at a time


def test_resume_accepting_the_decode_list_goes_on_after_decode(tmp_path):
    s, conn, client = setup(tmp_path)
    tid = artist_task.queue(conn, "Broken")
    conn.execute("UPDATE tasks SET state = 'stopped', step = 'decode', note = 'decode: 1 failed' WHERE id = ?", (tid,))
    r = client.post(f"/api/v1/tasks/{tid}/resume", json={"accept_decode": True}, headers=ME)
    assert r.json() == {"task": tid, "skipped": "decode"}
    t = tasks.get(conn, tid)
    assert t["state"] == "queued" and json.loads(t["args"])["accept_decode"] is True
    assert tasks.done_steps(conn, tid) == {"decode"}
    assert client.post(f"/api/v1/tasks/{tid}/resume", json={}, headers=ME).status_code == 409


def test_stop_and_loop(tmp_path):
    s, conn, client = setup(tmp_path)
    tid = artist_task.queue(conn, "Small")
    conn.execute("UPDATE tasks SET state = 'running' WHERE id = ?", (tid,))
    assert client.post(f"/api/v1/tasks/{tid}/stop", json={}, headers=ME).status_code == 200
    assert tasks.get(conn, tid)["stop_requested"] == 1
    conn.execute("UPDATE tasks SET state = 'done' WHERE id = ?", (tid,))
    assert client.post(f"/api/v1/tasks/{tid}/stop", json={}, headers=ME).status_code == 409
    assert client.put("/api/v1/loop", json={"on": True}, headers=ME).json() == {"loop": "on"}
    assert tasks.setting(conn, "loop") == "on"
    ev = conn.execute("SELECT who, kind FROM events WHERE kind = 'setting'").fetchone()
    assert (ev["who"], ev["kind"]) == ("alice", "setting")


def test_any_running_task_shows_as_running(tmp_path):
    s, conn, client = setup(tmp_path)
    lib = tmp_path / "library.db"
    beets = sqlite3.connect(lib)
    beets.execute("CREATE TABLE albums (id INTEGER PRIMARY KEY, albumartist TEXT, album TEXT)")
    beets.execute("INSERT INTO albums VALUES (7, 'Somebody', 'First <Album>')")
    beets.commit()
    client = TestClient(create_app(replace(s, beets_library=lib)))
    runs = tasks.enqueue(conn, "rematch", {"album": 7, "release": "x"}, who="alice")
    for kind, args in (("cover-apply", {"album_id": 8}), ("artist", {"artist": "Small"}), ("covers-scan", {}),
                       ("put-back", {"folder": "/x/Some Folder/"})):  # fmt: skip
        tasks.enqueue(conn, kind, args)
    # between two tasks nothing runs, and the page says the next one is about to
    page = client.get("/queue", headers=ME).text
    assert "Nothing runs. The next one starts" in page and "location.reload(), 15000" in page
    conn.execute("UPDATE tasks SET state = 'running', step = 'import' WHERE id = ?", (runs,))
    q = client.get("/api/v1/queue").json()
    assert [(t["kind"], t["about"], t["log"]) for t in q["running"]] == [("rematch", "Somebody – First <Album>", "")]
    assert [(t["kind"], t["about"]) for t in q["waiting"]] == [
        ("cover-apply", "album 8"), ("artist", "Small"), ("covers-scan", ""), ("put-back", "Some Folder")]  # fmt: skip
    page = client.get("/queue", headers=ME).text
    assert "Nothing runs" not in page and "<b>rematch</b> · Somebody – First &lt;Album&gt;" in page
    waiting = page.split('<ol id="waiting">')[1].split("</ol>")[0]
    assert waiting.count("<li>") == 4 and "rematch" not in waiting
    assert waiting.index("cover-apply") < waiting.index("Small") < waiting.index("covers-scan")


def test_artist_and_task_routes(tmp_path):
    s, conn, client = setup(tmp_path)
    tid = artist_task.queue(conn, "Small", who="alice")
    a = client.get("/api/v1/artists/Small").json()
    assert a["tasks"][0]["id"] == tid and a["status"] == "queued"
    assert client.get("/api/v1/artists/Nobody").status_code == 404
    assert [x["name"] for x in client.get("/api/v1/artists?status=stopped").json()] == ["Broken"]
    t = client.get(f"/api/v1/tasks/{tid}").json()
    assert t["args"] == {"artist": "Small"} and t["steps"] == [] and t["log"] == ""
    spec = client.get("/api/v1/openapi.json").json()
    for path in ("/api/v1/queue", "/api/v1/artists/{name}/run", "/api/v1/tasks/{task_id}/resume", "/api/v1/loop"):
        assert path in spec["paths"], path


def test_the_log_tail_is_plain_text(tmp_path):
    s, conn, client = setup(tmp_path)
    tid = artist_task.queue(conn, "Small")
    (tmp_path / "work" / "Small").mkdir(parents=True)
    (tmp_path / "work" / "Small" / "run-1.log").write_text("Match (\x1b[1;32m99.5%\x1b[39;49;00m):\n")
    assert client.get(f"/api/v1/tasks/{tid}").json()["log"] == "Match (99.5%):\n"
