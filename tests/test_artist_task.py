"""The artist task: the pipeline's steps run by the worker, the lock, a
stop and its resume, the loop, a plan, and beets' config kept apart from
the library."""

import json
import os
import shutil
from dataclasses import replace

from test_beets import OFFLINE
from test_pipeline import needs_tools, settings_for

from yamlo import artist_task, fixtures, navidrome, tasks
from yamlo.pipeline import Options, Pipeline, lock, lock_holder
from yamlo.worker import Worker

OFF = {"as_is": True, "plugins": OFFLINE, "identify": False, "sets": {"wave": "test"}}


def fake_artist(music, name="A", albums=1):
    """An artist folder of files that look like audio (enough for the steps
    before decode)."""
    for i in range(albums):
        d = music / name / f"200{i} - Album {i}"
        d.mkdir(parents=True)
        (d / "01 One.flac").write_bytes(b"not really flac")
    return music / name


def artist_row(w, name):
    return w.conn.execute("SELECT * FROM artists WHERE name = ?", (name,)).fetchone()


def test_a_stop_request_ends_it_and_gives_the_lock_back(tmp_path):
    fake_artist(tmp_path / "music")
    w = Worker(settings_for(tmp_path), name="w")
    tid = artist_task.queue(w.conn, "A", who="alice", **OFF)
    w.conn.execute("UPDATE tasks SET stop_requested = 1 WHERE id = ?", (tid,))
    assert w.run_once() == "stopped"
    a = artist_row(w, "A")
    assert a["status"] == "stopped:decode" and "stop requested" in a["note"]
    assert lock_holder(str(tmp_path / "work")) == ""
    st = json.load(open(tmp_path / "work" / "A" / "status.json"))
    assert st["status"] == "stopped:decode"


def test_another_holder_of_the_lock_stops_it_without_touching_the_artist(tmp_path):
    fake_artist(tmp_path / "music")
    w = Worker(settings_for(tmp_path), name="w")
    lock(str(tmp_path / "work"), "B", holder="by-hand")
    tid = artist_task.queue(w.conn, "A", **OFF)
    assert w.run_once() == "stopped"
    assert "locked by: B\tby-hand" in tasks.get(w.conn, tid)["note"]
    assert artist_row(w, "A") is None
    assert lock_holder(str(tmp_path / "work")).startswith("B\tby-hand")


def test_the_task_takes_its_own_lock_back_after_a_restart(tmp_path):
    lock(str(tmp_path), "A", holder="task:7")
    assert lock(str(tmp_path), "A", holder="task:7")
    assert lock_holder(str(tmp_path)).startswith("A\ttask:7")


def test_a_missing_folder_stops_the_task(tmp_path):
    (tmp_path / "music").mkdir()
    w = Worker(settings_for(tmp_path), name="w")
    tid = artist_task.queue(w.conn, "Nobody", **OFF)
    assert w.run_once() == "stopped"
    assert "no folder" in tasks.get(w.conn, tid)["note"]
    assert lock_holder(str(tmp_path / "work")) == ""


def test_one_open_task_per_artist(tmp_path):
    w = Worker(settings_for(tmp_path), name="w")
    artist_task.queue(w.conn, "A")
    try:
        artist_task.queue(w.conn, "A")
    except ValueError as e:
        assert "open already" in str(e)
    else:
        raise AssertionError("a second task was queued")
    artist_task.queue(w.conn, "A", plan=True)  # a plan beside it is fine


def test_the_loop_takes_the_smallest_queued_artist(tmp_path):
    w = Worker(settings_for(tmp_path), name="w")
    for name, size, status in (("Big", 900, "queued"), ("Small", 10, "queued"), ("Done", 1, "imported")):
        w.conn.execute("INSERT INTO artists (name, status, size_bytes, updated) VALUES (?, ?, ?, 'x')",
                       (name, status, size))  # fmt: skip
    assert w.next_artist() is None  # the loop is off
    tasks.set_setting(w.conn, "loop", "on", who="alice")
    tid = w.next_artist()
    assert json.loads(tasks.get(w.conn, tid)["args"]) == {"artist": "Small"}
    assert w.next_artist() is None  # one artist task at a time


def test_beets_config_goes_apart_from_the_library(tmp_path):
    lib = tmp_path / "beets-flask"
    lib.mkdir()
    (lib / "config.yaml").write_text("someone else's\n")
    s = settings_for(tmp_path, beets_dir=None, beets_config_dir=tmp_path / "yamlo-beets",
                     beets_library=lib / "library.db")  # fmt: skip
    fake_artist(tmp_path / "music")
    b = Pipeline(s, "A", Options(), say=lambda m: None).beets
    assert b.library_db == str(lib / "library.db")
    assert (tmp_path / "yamlo-beets" / "config.yaml").exists()
    assert (lib / "config.yaml").read_text() == "someone else's\n"
    assert sorted(os.listdir(lib)) == ["config.yaml"]


@needs_tools
def test_a_plan_task_writes_under_the_data_dir_only(tmp_path):
    fixtures.make(tmp_path / "music")
    s = settings_for(tmp_path)
    w = Worker(s, name="w")
    tid = artist_task.queue(w.conn, "Fixture Artist", plan=True, **OFF)
    assert w.run_once() == "done"
    res = artist_task.summary(w.conn, tid)["steps"][-1]["result"]
    assert res["status"] == "would stop:decode"
    assert (tmp_path / "data" / "plans" / "Fixture Artist" / "decode.tsv").exists()
    assert not (tmp_path / "work").exists()
    assert artist_row(w, "Fixture Artist") is None


@needs_tools
def test_the_fixture_artist_through_the_worker(tmp_path):
    artist = fixtures.make(tmp_path / "music")
    s = replace(settings_for(tmp_path), navidrome_url="http://nd.test", navidrome_user="u", navidrome_password="p")
    w = Worker(s, name="w")
    tid = artist_task.queue(w.conn, "Fixture Artist", who="alice", **OFF)

    def scans():
        return [r["who"] for r in w.conn.execute("SELECT who FROM tasks WHERE kind = ?", (navidrome.SCAN_KIND,))]

    # the truncated FLAC stops it at decode
    assert w.run_once() == "stopped"
    assert artist_row(w, "Fixture Artist")["status"] == "stopped:decode" and scans() == []
    note = tasks.get(w.conn, tid)["note"]
    assert note.startswith("decode: ") and not note.startswith("decode: decode:"), note
    assert lock_holder(str(tmp_path / "work")) == ""
    # a person deals with it and resumes the task: it goes on at decode
    shutil.rmtree(artist / "2005 - Damaged Twins")
    assert tasks.resume(w.conn, tid, who="alice")
    out = w.run_once()
    log = open(sorted((tmp_path / "work" / "Fixture Artist").glob("run-*.log"))[-1]).read()
    assert out == "done", log[-3000:]
    a = artist_row(w, "Fixture Artist")
    # the hard-linked album stays where it is; the discs in one file, of which
    # nothing says what release they are, wait for a person
    assert a["status"] == "parked" and "1 audio files still in the folder" in a["note"], dict(a)
    assert "4 whole-disc releases wait for a person" in a["note"], dict(a)
    steps = [s["step"] for s in artist_task.summary(w.conn, tid)["steps"]]
    assert steps[-1] == "finish" and "check" in steps
    assert scans() == [f"task:{tid}"]  # Navidrome is asked to look
    assert lock_holder(str(tmp_path / "work")) == ""


def test_a_step_a_person_accepted_stays_on_the_record(tmp_path):
    fake_artist(tmp_path / "music")
    w = Worker(settings_for(tmp_path), name="w")
    tid = artist_task.queue(w.conn, "A", **OFF)
    w.conn.execute("UPDATE tasks SET stop_requested = 1 WHERE id = ?", (tid,))
    assert w.run_once() == "stopped"
    w.conn.execute("UPDATE tasks SET note = 'decode: 1 of 1 files failed (decode.tsv); look' WHERE id = ?", (tid,))
    assert tasks.resume(w.conn, tid, who="alice", args={"accept_decode": True}, skip="decode")
    w.run_once()  # the fake file goes as far as it can; the record is what counts here
    st = json.load(open(tmp_path / "work" / "A" / "status.json"))
    assert "decode accepted by alice (decode: 1 of 1 files failed (decode.tsv))" in st["notes"], st


def test_beets_shares_another_tools_import_history_when_told(tmp_path):
    import yaml

    from yamlo.pipeline import make_beets

    s = settings_for(tmp_path, beets_dir=None, beets_config_dir=tmp_path / "yb", beets_library=tmp_path / "library.db",
                     beets_statefile=tmp_path / "other" / "state.pickle")  # fmt: skip
    make_beets(s, str(tmp_path / "music"))
    cfg = yaml.safe_load((tmp_path / "yb" / "config.yaml").read_text())
    assert cfg["statefile"] == str(tmp_path / "other" / "state.pickle")
    make_beets(settings_for(tmp_path, beets_dir=tmp_path / "plain"), str(tmp_path / "music"))
    assert "statefile" not in yaml.safe_load((tmp_path / "plain" / "config.yaml").read_text())
