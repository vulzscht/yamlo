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


def test_the_ticked_ones_run_together_or_not_at_all(tmp_path):
    s = settings_for(tmp_path)
    w = Worker(s, name="w")
    client = TestClient(create_app(s))
    files = [tmp_path / f"{n}.bin" for n in range(4)]
    for f in files:
        f.write_bytes(b"12345")
    a, b, c, other = [planned(w.conn, [f], target=f.name) for f in files]
    text = client.get("/deletes", headers=ME).text
    assert text.count('data-tick="') == 4 and 'id="ticked"' in text
    url = "/api/v1/deletes/run"
    # an agent's token, or nobody: refused, as for one plan
    tok = tokens.create(w.conn, "agent", "write")
    for headers in ({"authorization": f"Bearer {tok}"}, {}):
        r = client.post(url, json={"deletes": [a, b]}, headers=headers)
        assert (r.status_code, r.json()["rule"]) == (403, "delete-needs-a-person")
    assert client.post(url, json={"deletes": []}, headers=ME).status_code == 422
    # one of them cancelled since the page was opened: none starts
    deletes.cancel(w.conn, c, "alice")
    r = client.post(url, json={"deletes": [a, b, c, 999]}, headers=ME)
    assert (r.status_code, r.json()["rule"]) == (409, "not-planned")
    assert f"delete {c} was cancelled" in r.json()["detail"] and "delete 999 is not there" in r.json()["detail"]
    assert deletes.runs_waiting(w.conn) == {}
    # the rest, one named twice: a task each, by the person, and the unticked one stays
    r = client.post(url, json={"deletes": [a, b, a]}, headers=ME)
    assert r.status_code == 200 and len(r.json()["tasks"]) == 2
    assert [tasks.get(w.conn, t)["who"] for t in r.json()["tasks"]] == ["alice", "alice"]
    r = client.post(url, json={"deletes": [b, other]}, headers=ME)
    assert r.status_code == 409 and f"delete {b} is queued already" in r.json()["detail"]
    text = client.get("/deletes", headers=ME).text
    assert text.count('data-tick="') == 1 and f'data-tick="{other}"' in text
    assert w.run_once() == "done" and w.run_once() == "done" and w.run_once() is None
    assert [f.exists() for f in files] == [False, False, True, True]
    assert [deletes.get(w.conn, i)["state"] for i in (a, b, c, other)] == ["ran", "ran", "cancelled", "planned"]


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


def test_free_originals_counts_freed_ops_and_ignores_moved_extras(tmp_path):
    """An op whose originals are gone already was freed before: not a
    problem. A cover an op wrote that moved on as an album extra does not
    block its original; a missing audio output does."""
    s = settings_for(tmp_path)
    conn = db.open_db(s.app_db)
    music, work = tmp_path / "music", tmp_path / "work"
    norm = work / "A" / "normalise"
    rows = []
    # 1: freed before (its original is gone), outputs present
    out1 = music / "A" / "X" / "01.mp3"
    out1.parent.mkdir(parents=True)
    out1.write_bytes(b"a")
    rows.append(["t", "split", str(out1.parent), "x.mp3", "ok", "1", json.dumps([str(out1)]),
                 json.dumps([str(norm / "originals" / "A" / "X" / "x.mp3")]), ""])  # fmt: skip
    # 2: its cover output moved on (not followed), the audio is there, the original too
    out2 = music / "A" / "Y" / "01.mp3"
    out2.parent.mkdir(parents=True)
    out2.write_bytes(b"b")
    orig2 = norm / "originals" / "A" / "Y" / "y.mp3"
    orig2.parent.mkdir(parents=True)
    orig2.write_bytes(b"y" * 40)
    outs2 = json.dumps([str(out2), str(out2.parent / "cover.jpg")])
    rows.append(["t", "split", str(out2.parent), "y.mp3", "ok", "1", outs2, json.dumps([str(orig2)]), ""])
    # 3: an audio output is missing: its original stays
    orig3 = norm / "originals" / "A" / "Z" / "z.mp3"
    orig3.parent.mkdir(parents=True)
    orig3.write_bytes(b"z" * 10)
    outs3 = json.dumps([str(music / "A" / "Z" / "01.mp3")])
    rows.append(["t", "split", str(music / "A" / "Z"), "z.mp3", "ok", "1", outs3, json.dumps([str(orig3)]), ""])
    (norm / "done.tsv").write_text("".join("\t".join(r) + "\n" for r in rows))
    conn.execute("INSERT INTO artists (name, status, updated) VALUES ('A', 'parked', 'x')")
    did = deletes.plan_now(conn, s, "free-originals", "A", "agent")
    plan = json.loads(deletes.get(conn, did)["plan"])
    assert [f["path"] for f in plan["files"]] == [str(orig2)], plan
    assert any("2 ops verified" in c for c in plan["checks"]) and any("1 ops not verified" in c for c in plan["checks"])


def test_a_plan_with_nothing_to_free_is_nothing(tmp_path):
    s = settings_for(tmp_path)
    conn = db.open_db(s.app_db)
    norm = tmp_path / "work" / "A" / "normalise"
    orig = norm / "originals" / "A" / "Z" / "z.mp3"
    orig.parent.mkdir(parents=True)
    orig.write_bytes(b"z")
    row = ["t", "split", str(tmp_path / "music" / "A" / "Z"), "z.mp3", "ok", "1",
           json.dumps([str(tmp_path / "music" / "A" / "Z" / "01.mp3")]), json.dumps([str(orig)]), ""]  # fmt: skip
    (norm / "done.tsv").write_text("\t".join(row) + "\n")
    conn.execute("INSERT INTO artists (name, status, updated) VALUES ('A', 'parked', 'x')")
    did = deletes.plan_now(conn, s, "free-originals", "A", "agent")
    assert deletes.get(conn, did)["state"] == "nothing"


def test_the_page_lists_newest_first_by_album_and_points_at_a_new_plan(tmp_path):
    s = settings_for(tmp_path)
    w = Worker(s, name="w")
    client = TestClient(create_app(s))
    f = tmp_path / "old.bin"
    f.write_bytes(b"1")
    old = planned(w.conn, [f], target="/q/old")
    plan = {"moves": [{"from": "/lib/A/x", "to": "/q/A/x", "album_id": 7, "why": "your pick", "bytes": 2_000_000_000}],
            "rows": [{"album_id": 7, "albumartist": "Artist", "album": "Record", "path": "/lib/A/x"}]}  # fmt: skip
    cur = w.conn.execute(
        "INSERT INTO deletes (kind, target, plan, files, bytes, state, planned_by, planned_at)"
        " VALUES ('test-kind', '3', ?, 0, 0, 'planned', 'agent', ?)",
        (json.dumps(plan), db.now()),
    )
    new = int(cur.lastrowid)
    text = client.get("/deletes", headers=ME).text
    assert text.index(f'id="delete-{new}"') < text.index(f'id="delete-{old}"')
    assert "<b>Artist - Record</b>" in text and "1 album folder · 2.00 GB" in text
    # a button's plan: the page waits for its task, then marks the card it made
    tid = tasks.enqueue(w.conn, "delete-plan", {"kind": "test-kind", "target": "t"}, who="alice")
    assert '"state": "queued"' in client.get(f"/deletes?task={tid}", headers=ME).text
    assert w.run_once() == "done"
    _, did = deletes.plan_task(w.conn, tid)
    text = client.get(f"/deletes?task={tid}", headers=ME).text
    assert did is not None and f'"delete": {did}' in text


def test_a_queued_run_shows_as_running_until_the_worker_ends_it(tmp_path):
    s = settings_for(tmp_path)
    w = Worker(s, name="w")
    client = TestClient(create_app(s))
    f = tmp_path / "x.bin"
    f.write_bytes(b"12345")
    did = planned(w.conn, [f])
    tid = client.post(f"/api/v1/deletes/{did}/run", json={}, headers=ME).json()["task"]
    text = client.get("/deletes", headers=ME).text
    assert f'data-running="{tid}"' in text and f'data-run="{did}"' not in text
    assert w.run_once() == "done"
    text = client.get("/deletes", headers=ME).text
    assert 'data-running="' not in text and f'id="delete-{did}"' not in text
    r = client.post(f"/api/v1/deletes/{did}/run", json={}, headers=ME)
    assert r.status_code == 409 and "has run already" in r.json()["detail"]
