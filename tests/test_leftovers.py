"""After an import: what the downloads have too goes from the artist's
folder, and the folder with it; nothing in the downloads changes, and what
is only in the folder stays."""

import csv
import json
import os
import shutil

import pytest
from test_artist_task import OFF
from test_bring import s, seen, status, work  # noqa: F401  (s is the fixture)
from test_pipeline import needs_tools, settings_for

from yamlo import artist_task, bring, db, fixtures, leftovers, tasks
from yamlo.worker import Worker


def put(path, data="x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data)
    return path


def clean(s, artist="Band"):  # noqa: F811
    """The task, run: its state, and its result or the note of its stop."""
    c = db.open_db(s.app_db)
    tid = tasks.enqueue(c, leftovers.KIND, {"artist": artist}, who="alice")
    state = work(s, 1)[0]
    r = c.execute("SELECT result FROM task_steps WHERE task_id = ?", (tid,)).fetchone()
    out = json.loads(r["result"]) if r else tasks.get(c, tid)["note"]
    c.close()
    assert not (s.work_dir / "lock").exists()
    return state, out


@pytest.fixture
def brought(s):  # noqa: F811
    """A release linked in, its audio imported already: text and a scan left."""
    put(s.downloads_dir / "All" / "New" / "info" / "about.txt")
    put(s.downloads_dir / "All" / "New" / "Scans" / "back.jpg", "jpg")
    bring.link_tree(str(s.downloads_dir / "All" / "New"), str(s.music_root / "Band" / "All" / "New"))
    status(s, to="imported")
    return s


def test_what_the_downloads_have_too_goes_and_the_folder_with_it(brought):
    s, band = brought, brought.music_root / "Band"  # noqa: F811
    put(band / "All" / ".DS_Store")
    put(band / "All" / "@eaDir" / "x" / "thumb.jpg")
    # under another name here than there
    os.rename(band / "All" / "New" / "info" / "about.txt", band / "readme.txt")
    before = seen(s.downloads_dir)
    assert clean(s) == ("done", {"files": 2, "folder": "gone"})
    assert not band.exists() and seen(s.downloads_dir) == before
    with open(s.work_dir / "Band" / "leftovers.tsv", encoding="utf-8") as fh:
        rows = [(os.path.relpath(r[1], band), os.path.relpath(r[2], s.downloads_dir))
                for r in csv.reader(fh, delimiter="\t")]  # fmt: skip
    assert rows == [("All/New/Scans/back.jpg", "All/New/Scans/back.jpg"), ("readme.txt", "All/New/info/about.txt")]
    assert clean(s) == ("done", {"files": 0, "folder": "gone"})  # and again
    assert status(s)[0] == "imported"


def test_what_is_only_here_stays(brought, tmp_path):
    s, band = brought, brought.music_root / "Band"  # noqa: F811
    put(band / "Mine" / "notes.txt")
    # the same words as in the downloads, but a file of its own
    shutil.copy2(s.downloads_dir / "All" / "New" / "info" / "about.txt", band / "Mine" / "about.txt")
    # a second name of something that is not in the downloads
    os.link(put(tmp_path / "elsewhere.txt"), band / "Mine" / "linked.txt")
    os.symlink(s.downloads_dir / "All", band / "Mine" / "way")
    before = seen(s.downloads_dir)
    state, out = clean(s)
    assert state == "done" and out == {"files": 2, "folder": "stays", "note": "4 files are only here: they stay"}
    assert [p.name for p in band.iterdir()] == ["Mine"]
    assert sorted(p.name for p in (band / "Mine").iterdir()) == ["about.txt", "linked.txt", "notes.txt", "way"]
    assert seen(s.downloads_dir) == before


def test_audio_still_there_leaves_all_of_it(brought):
    s, band = brought, brought.music_root / "Band"  # noqa: F811
    put(s.downloads_dir / "All" / "New" / "01 One.flac")
    os.link(s.downloads_dir / "All" / "New" / "01 One.flac", band / "All" / "New" / "01 One.flac")
    before = seen(band)
    state, out = clean(s)
    assert state == "done" and out["files"] == 0 and "audio files" in out["note"]
    assert seen(band) == before


def test_the_last_name_of_a_file_never_goes(brought, monkeypatch):
    s, band = brought, brought.music_root / "Band"  # noqa: F811
    real = leftovers.seeded

    def then_gone(*a, **k):
        out = real(*a, **k)
        shutil.rmtree(s.downloads_dir / "All")  # the torrent was removed meanwhile
        return out

    monkeypatch.setattr(leftovers, "seeded", then_gone)
    assert clean(s)[1] == {"files": 0, "folder": "stays", "note": "2 files are only here: they stay"}
    assert (band / "All" / "New" / "info" / "about.txt").read_text() == "x"


def test_an_empty_folder_goes_and_no_downloads_are_needed(s):  # noqa: F811
    (s.music_root / "Band" / "a" / "b").mkdir(parents=True)
    put(s.music_root / "Band" / "a" / "Thumbs.db")
    shutil.rmtree(s.downloads_dir)
    status(s, to="parked")
    assert clean(s) == ("done", {"files": 0, "folder": "gone"})
    assert not (s.music_root / "Band").exists()


def test_what_is_refused(brought):
    s = brought  # noqa: F811
    before = seen(s.music_root)
    for to in ("queued", "stopped:decode", "running:import"):
        status(s, to=to)
        state, note = clean(s)
        assert state == "stopped" and "not imported" in note
    c = db.open_db(s.app_db)
    (s.music_root / "Way").symlink_to(s.music_root / "Band")
    for name in ("downloads", "library", "_work", "..", ".", "", "Band/All", "Way"):
        c.execute("INSERT INTO artists (name, status, updated) VALUES (?, 'imported', 'x')", (name,))
        state, note = clean(s, name)
        assert state == "stopped" and "not a" in note, name
    c.close()
    (s.music_root / "Way").unlink()
    assert {k: v for k, v in seen(s.music_root).items() if not k.startswith("_work")} == before


@needs_tools
def test_an_import_queues_it_and_a_plan_does_not(tmp_path):
    made = fixtures.make(tmp_path / "made")
    down = tmp_path / "music" / "downloads" / "A"
    shutil.copytree(made / "2004 - Twins", down / "2004 - Twins")
    put(down / "about.txt")
    top = tmp_path / "music" / "A"
    bring.link_tree(str(down), str(top))
    before = seen(down)
    w = Worker(settings_for(tmp_path, downloads_dir=tmp_path / "music" / "downloads", root_skip=("downloads",)), "w")

    def queued():
        return [r["id"] for r in w.conn.execute("SELECT id FROM tasks WHERE kind = 'leftovers'")]

    artist_task.queue(w.conn, "A", plan=True, **OFF)
    assert w.run_once() == "done" and not queued() and top.exists()
    artist_task.queue(w.conn, "A", who="alice", **OFF)
    assert w.run_once() == "done" and len(queued()) == 1 and (top / "about.txt").exists()
    while w.run_once():
        pass
    t = tasks.get(w.conn, queued()[0])
    assert (t["state"], t["who"]) == ("done", "alice")
    assert not top.exists() and seen(down) == before
