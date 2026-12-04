"""The artist queue: an earlier tool's tracker imported (again), and new
folders at the root found by a scan."""

import csv
import json

from test_pipeline import settings_for

from yamlo import artist_task, artists, db, tasks
from yamlo.worker import Worker

COLS = ["artist", "status", "audio_files", "size_gb", "images", "linked", "albums_matched", "albums_skipped",
        "freed_gb", "started", "updated", "note"]  # fmt: skip


def write_tracker(work, rows):
    work.mkdir(parents=True, exist_ok=True)
    with open(work / "tracker.tsv", "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, delimiter="\t")
        w.writerow(COLS)
        for r in rows:
            w.writerow([r.get(c, "") for c in COLS])


def tracker_fixture(work):
    write_tracker(work, [
        {"artist": "Freed", "status": "originals-freed", "audio_files": "10", "size_gb": "1.5"},
        {"artist": "Waits", "status": "waiting-in-beets-flask", "audio_files": "3", "size_gb": "0.2"},
        {"artist": "Broken", "status": "stopped:decode", "audio_files": "7", "size_gb": "0.7", "note": "2 failed"},
        {"artist": "Half", "status": "running:import", "size_gb": "x"},
        {"artist": "Next", "status": "queued", "size_gb": "0.1"},
    ])  # fmt: skip
    (work / "Broken").mkdir()
    (work / "Broken" / "decode.tsv").write_text(
        "path\tsize\tcodec\tverdict\terror\n/m/a.flac\t1\tflac\tstop\tbad\n/m/b.mp3\t1\tmp3\tignore\tx\n"
    )
    (work / "Waits").mkdir()
    (work / "Waits" / "parked.tsv").write_text("t\talbum\t/m/W/1\t/i/W/1\nt\ttorrent\t/m/x.torrent\t/i/x.torrent\n")


def test_import_maps_statuses_and_keeps_the_row(tmp_path):
    work = tmp_path / "work"
    tracker_fixture(work)
    conn = db.open_db(tmp_path / "app.db")
    dry = artists.import_tracker(conn, str(work))
    assert dry["new"] == 5 and conn.execute("SELECT COUNT(*) FROM artists").fetchone()[0] == 0
    counts = artists.import_tracker(conn, str(work), apply=True)
    assert counts == dry
    got = {r["name"]: r for r in conn.execute("SELECT * FROM artists")}
    assert {n: r["status"] for n, r in got.items()} == {
        "Freed": "freed", "Waits": "parked", "Broken": "stopped:decode", "Half": "stopped:import", "Next": "queued"
    }  # fmt: skip
    assert got["Freed"]["size_bytes"] == 1_500_000_000 and got["Half"]["size_bytes"] is None
    assert got["Broken"]["note"] == "2 failed"
    src = json.loads(got["Broken"]["source_row"])
    assert src["status"] == "stopped:decode" and src["decode_stops"] == 1
    assert json.loads(got["Waits"]["source_row"])["parked_albums"] == 1


def test_import_again_leaves_what_yamlo_ran(tmp_path):
    work = tmp_path / "work"
    tracker_fixture(work)
    conn = db.open_db(tmp_path / "app.db")
    artists.import_tracker(conn, str(work), apply=True)
    tid = artist_task.queue(conn, "Next")
    conn.execute("UPDATE artists SET status = 'imported' WHERE name = 'Next'")
    counts = artists.import_tracker(conn, str(work), apply=True)
    assert counts["refreshed"] == 4 and counts["left alone (yamlo's own)"] == 1
    row = conn.execute("SELECT status, task_id FROM artists WHERE name = 'Next'").fetchone()
    assert (row["status"], row["task_id"]) == ("imported", tid)


def test_scan_adds_new_root_folders(tmp_path):
    music = tmp_path / "music"
    for d in ("Known", "New Band", "Hollow", "_wave", ".Trash", "@eaDir", "sort-me", "work", "library"):
        (music / d).mkdir(parents=True)
    (music / "New Band" / "2001 - A").mkdir()
    (music / "New Band" / "2001 - A" / "01.flac").write_bytes(b"x" * 10)
    (music / "New Band" / "2001 - A" / "cover.jpg").write_bytes(b"y" * 5)
    (music / "loose.flac").write_bytes(b"z")
    s = settings_for(tmp_path, work_dir=music / "work", library_dir=music / "library", root_skip=("_*", "sort-*"))
    w = Worker(s, name="w")
    w.conn.execute("INSERT INTO artists (name, status, updated) VALUES ('Known', 'imported', 'x')")
    tid = tasks.enqueue(w.conn, "scan", who="alice")
    assert w.run_once() == "done"
    res = json.loads(w.conn.execute("SELECT result FROM task_steps WHERE task_id = ?", (tid,)).fetchone()[0])
    assert res == {"new": ["New Band"], "empty": ["Hollow"]}
    row = w.conn.execute("SELECT * FROM artists WHERE name = 'New Band'").fetchone()
    assert (row["status"], row["audio_files"], row["size_bytes"], row["source"]) == ("queued", 1, 15, "scan")
    assert w.conn.execute("SELECT status FROM artists WHERE name = 'Hollow'").fetchone()[0] == "empty"
    # the band's audio goes away (a person moved it); the next scan says so
    (music / "New Band" / "2001 - A" / "01.flac").unlink()
    tasks.enqueue(w.conn, "scan")
    w.run_once()
    assert w.conn.execute("SELECT status FROM artists WHERE name = 'New Band'").fetchone()[0] == "empty"
    assert w.conn.execute("SELECT COUNT(*) FROM artists").fetchone()[0] == 3
    # the loop never takes an empty folder
    tasks.set_setting(w.conn, "loop", "on")
    assert w.next_artist() is None
