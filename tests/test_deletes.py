"""Deletes: planned with their exact list, run only by a person, exactly the
list and nothing more, refused when a file changed since the plan; freeing
an artist's originals; the scheduler."""

import json
import os
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from test_pipeline import settings_for

from yamlo import db, deletes, tasks, tokens
from yamlo.web import create_app
from yamlo.worker import Worker

ME = {"x-authentik-username": "alice"}


def planned(conn, files, dirs=(), kind="test-kind", target="t"):
    plan = {"files": [{"path": str(f), "size": os.path.getsize(f)} for f in files], "dirs": [str(d) for d in dirs]}
    cur = conn.execute(
        "INSERT INTO deletes (kind, target, plan, files, bytes, state, planned_by, planned_at)"
        " VALUES (?, ?, ?, ?, ?, 'planned', 'agent', ?)",
        (kind, target, json.dumps(plan), len(files), sum(os.path.getsize(f) for f in files), db.now()),
    )
    return int(cur.lastrowid)


deletes.kind("test-kind", lambda c, s, t: {"files": []}, lock=False)


def test_only_a_person_runs_a_delete(tmp_path):
    s = settings_for(tmp_path)
    client = TestClient(create_app(s))
    conn = db.open_db(s.app_db)
    f = tmp_path / "x.bin"
    f.write_bytes(b"12345")
    did = planned(conn, [f])
    tok = tokens.create(conn, "agent", "write")
    r = client.post(f"/api/v1/deletes/{did}/run", json={}, headers={"authorization": f"Bearer {tok}"})
    assert (r.status_code, r.json()["rule"]) == (403, "delete-needs-a-person")
    r = client.post(f"/api/v1/deletes/{did}/run", json={})
    assert (r.status_code, r.json()["rule"]) == (403, "delete-needs-a-person")
    # an agent may plan (a plan deletes nothing) and read the list
    r = client.post("/api/v1/deletes/plan", json={"kind": "test-kind", "target": "t"},
                    headers={"authorization": f"Bearer {tok}"})  # fmt: skip
    assert r.status_code == 200
    assert client.get(f"/api/v1/deletes/{did}", headers={"authorization": f"Bearer {tok}"}).json()["files"] == 1
    r = client.post(f"/api/v1/deletes/{did}/run", json={}, headers=ME)
    assert r.status_code == 200
    assert tasks.get(conn, r.json()["task"])["who"] == "alice"
    assert client.post(f"/api/v1/deletes/{did}/run", json={}, headers=ME).json()["rule"] == "not-planned"
    page = client.get("/deletes", headers=ME)
    assert page.status_code == 200 and "x.bin" in page.text


def test_a_run_deletes_exactly_the_list(tmp_path):
    s = settings_for(tmp_path)
    w = Worker(s, name="w")
    d = tmp_path / "originals" / "A"
    d.mkdir(parents=True)
    (d / "image.flac").write_bytes(b"x" * 10)
    (d / "image.cue").write_bytes(b"cue")
    (tmp_path / "keep.flac").write_bytes(b"y")
    did = planned(w.conn, [d / "image.flac", d / "image.cue"], dirs=[d, d.parent])
    deletes.queue_run(w.conn, did, "alice")
    assert w.run_once() == "done"
    row = deletes.get(w.conn, did)
    assert row["state"] == "ran" and row["ran_by"] == "alice"
    assert json.loads(row["result"]) == {"files": 2, "bytes": 13, "dirs": 2}
    assert not d.parent.exists() and (tmp_path / "keep.flac").exists()


def test_a_file_changed_since_the_plan_stops_it_with_nothing_deleted(tmp_path):
    s = settings_for(tmp_path)
    w = Worker(s, name="w")
    a, b = tmp_path / "a.flac", tmp_path / "b.flac"
    a.write_bytes(b"aaa")
    b.write_bytes(b"bbb")
    did = planned(w.conn, [a, b])
    b.write_bytes(b"bbbb, rewritten")
    deletes.queue_run(w.conn, did, "alice")
    assert w.run_once() == "stopped"
    assert a.exists() and b.exists()
    row = deletes.get(w.conn, did)
    assert row["state"] == "failed" and "size changed" in json.loads(row["result"])["note"]


def test_free_originals_lists_the_verified_originals_and_frees_them(tmp_path):
    s = settings_for(tmp_path)
    w = Worker(s, name="w")
    music, work = tmp_path / "music", tmp_path / "work"
    out = music / "A" / "1999 - X" / "01 One.mp3"
    out.parent.mkdir(parents=True)
    out.write_bytes(b"split output")
    orig = work / "A" / "normalise" / "originals" / "A" / "1999 - X" / "image.mp3"
    orig.parent.mkdir(parents=True)
    orig.write_bytes(b"x" * 100)
    done = work / "A" / "normalise" / "done.tsv"
    row = ["2026-01-01", "split", str(out.parent), "image.mp3", "ok", "1", json.dumps([str(out)]),
           json.dumps([str(orig)]), ""]  # fmt: skip
    done.write_text("\t".join(row) + "\n")
    w.conn.execute("INSERT INTO artists (name, status, updated) VALUES ('A', 'parked', 'x')")
    tasks.enqueue(w.conn, "delete-plan", {"kind": "free-originals", "target": "A"}, who="agent")
    assert w.run_once() == "done"
    d = w.conn.execute("SELECT * FROM deletes WHERE kind = 'free-originals'").fetchone()
    plan = json.loads(d["plan"])
    assert d["state"] == "planned" and [f["path"] for f in plan["files"]] == [str(orig)] and d["bytes"] == 100
    assert orig.exists()  # a plan deletes nothing
    deletes.queue_run(w.conn, d["id"], "alice")
    assert w.run_once() == "done"
    assert not orig.exists() and out.exists()
    a = w.conn.execute("SELECT status, note FROM artists WHERE name = 'A'").fetchone()
    assert a["status"] == "freed" and "0.00 GB" in a["note"]


def test_free_originals_refuses_an_artist_still_running(tmp_path):
    s = settings_for(tmp_path)
    conn = db.open_db(s.app_db)
    conn.execute("INSERT INTO artists (name, status, updated) VALUES ('B', 'stopped:decode', 'x')")
    did = deletes.plan_now(conn, s, "free-originals", "B", "agent")
    assert deletes.get(conn, did)["state"] == "nothing"


def test_the_scheduler_queues_once_per_slot(tmp_path):
    s = settings_for(tmp_path)
    w = Worker(s, name="w")
    w.conn.execute("INSERT INTO schedules (name, task_kind, every_minutes) VALUES ('tick', 'noop', 60)")
    assert len(w.due()) == 1
    assert w.due() == []  # its task is still queued
    w.run_once()  # runs it
    assert w.due() == []  # within the hour
    old = (datetime.now(UTC) - timedelta(minutes=61)).isoformat(timespec="seconds")
    w.conn.execute("UPDATE schedules SET last_run = ?", (old,))
    assert len(w.due()) == 1
    t = w.conn.execute("SELECT who FROM tasks ORDER BY id DESC").fetchone()
    assert t["who"] == "schedule:tick"
