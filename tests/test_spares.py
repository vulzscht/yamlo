"""Spare copies beside a FLAC (marked when a torrent may need them, removed
otherwise), and lossless files made from an MP3."""

import json
import os
import subprocess

import numpy as np
import pytest
from test_pipeline import NoNet, needs_tools, settings_for
from test_play import sheet

from yamlo import cards, db, fakes, spares, tasks
from yamlo.pipeline import Options, Pipeline, read_held
from yamlo.worker import Worker


def tone(path, seconds=4, freq=440, title="", n=0):
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = [x for k, v in (("title", title), ("track", str(n) if n else "")) if v for x in ("-metadata", f"{k}={v}")]
    codec = ["-c:a", "alac"] if path.name.endswith(".alac.m4a") else []
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"sine={freq}:r=44100:d={seconds}", *meta, *codec,
                    str(path)], check=True)  # fmt: skip
    return path


@pytest.fixture
def s(tmp_path):
    s = settings_for(tmp_path, downloads_dir=tmp_path / "music" / "downloads")
    (tmp_path / "music" / "downloads").mkdir(parents=True)
    (tmp_path / "music" / "Band").mkdir()
    s.torrents_dir.mkdir()
    return s


@pytest.fixture
def c(s):
    return db.open_db(s.app_db)


def sweep(c, s, broken=frozenset(), **kw):
    out = s.work_dir / "Band"
    out.mkdir(parents=True, exist_ok=True)
    w = spares.Sweep(c, s, "Band", str(s.music_root / "Band"), str(out), **kw)
    w.alac()
    w.lossy(broken)
    return w


@needs_tools
def test_only_the_lossy_copy_of_the_same_track_goes(c, s):
    a = s.music_root / "Band" / "Album"
    tone(a / "01 One.flac", title="One", n=1)
    one = tone(a / "01 One.mp3", title="One", n=1)
    other = tone(a / "02 Two.mp3", 6, title="Two", n=2)
    longer = tone(a / "01 One live.mp3", 9, title="One", n=1)
    plan = sweep(c, s, apply=False)
    assert plan.removed == [str(one)] and one.exists() and not spares.rows(c)
    w = sweep(c, s)
    assert w.removed == [str(one)] and not w.marked and not one.exists() and other.exists() and longer.exists()
    row = spares.rows(c)[0]
    assert (row["state"], row["better"]) == ("removed", str(a / "01 One.flac"))


@needs_tools
def test_folders_that_differ_in_the_format_only(c, s):
    b = s.music_root / "Band"
    tone(b / "Album [FLAC]" / "01.flac")
    gone = tone(b / "Album [MP3 320]" / "01.mp3")
    stays = tone(b / "Album (Live) [MP3]" / "01.mp3")
    tone(b / "Set" / "flac" / "01.flac")
    sub = tone(b / "Set" / "mp3" / "01.mp3")
    assert sorted(sweep(c, s).removed) == sorted([str(gone), str(sub)]) and stays.exists()


@needs_tools
def test_the_tracks_of_a_disc_in_one_flac_count(c, s):
    a = s.music_root / "Band" / "Album"
    tone(a / "disc.flac", 9)
    sheet(a / "disc.cue", "disc.flac")
    two = tone(a / "mp3" / "02.mp3", 3, title="Two")
    # the folder "mp3" of the album holds the same tracks as the album itself
    os.rename(two, a / "02.mp3")
    assert sweep(c, s).removed == [str(a / "02.mp3")]


@needs_tools
def test_beside_a_damaged_flac_the_copy_stays(c, s):
    a = s.music_root / "Band" / "Album"
    f = tone(a / "01.flac")
    mp3 = tone(a / "01.mp3")
    data = f.read_bytes()
    f.write_bytes(data[: len(data) // 2])
    assert not sweep(c, s, {str(f)}).removed and mp3.exists()


@needs_tools
def test_a_seeded_copy_is_marked_and_never_brought_in_again(c, s):
    down = s.downloads_dir / "Album"
    tone(down / "01.flac")
    seeded = tone(down / "01.mp3")
    a = s.music_root / "Band" / "Album"
    a.mkdir()
    for p in down.iterdir():
        os.link(p, a / p.name)
    before = seeded.read_bytes()
    w = sweep(c, s)
    assert w.marked == [str(a / "01.mp3")] and not w.removed
    assert not (a / "01.mp3").exists() and seeded.read_bytes() == before
    assert spares.marked(c) == {str(seeded)}
    from yamlo.bring import link_tree

    link_tree(str(down), str(s.music_root / "Band" / "Again"), spares.marked(c))
    assert os.listdir(s.music_root / "Band" / "Again") == ["01.flac"]
    # unmarked, it is left alone from then on
    spares_task(c, s, seeded)
    os.link(seeded, a / "01.mp3")
    w = sweep(c, s)
    assert not w.marked and not w.removed and (a / "01.mp3").exists()


def spares_task(c, s, path):
    tid = tasks.enqueue(c, spares.UNSKIP, {"path": str(path)}, who="me")
    Worker(s, "w").run_once()
    t = c.execute("SELECT state, note FROM tasks WHERE id = ?", (tid,)).fetchone()
    assert t["state"] == "done", t["note"]


@needs_tools
def test_a_copy_a_saved_torrent_names_moves_aside_and_back(c, s):
    a = s.music_root / "Band" / "Album"
    tone(a / "01.flac")
    mp3 = tone(a / "01.mp3")
    make_torrent_of(s.torrents_dir / "x.torrent", mp3)
    w = sweep(c, s)
    assert w.marked == [str(mp3)] and not mp3.exists()
    row = spares.rows(c)[0]
    assert os.path.isfile(row["path"]) and row["was"] == str(mp3) and "torrent names it" in row["why"]
    spares_task(c, s, row["path"])
    assert mp3.exists() and not spares.rows(c)
    assert not sweep(c, s).marked and mp3.exists()


@needs_tools
def test_a_copy_with_another_name_somewhere_is_not_removed(c, s, tmp_path):
    a = s.music_root / "Band" / "Album"
    tone(a / "01.flac")
    mp3 = tone(a / "01.mp3")
    os.link(mp3, tmp_path / "elsewhere.mp3")
    assert sweep(c, s).marked == [str(mp3)]


@needs_tools
def test_an_alac_follows_the_same_split(c, s):
    a = s.music_root / "Band" / "Album"
    tone(a / "01.flac")
    here = tone(a / "02.alac.m4a", 5)
    kept = tone(a / "03.alac.m4a", 6)
    os.link(kept, s.downloads_dir / "03.m4a")
    w = sweep(c, s)
    assert w.removed == [str(here)] and w.marked == [str(kept)]
    assert (s.downloads_dir / "03.m4a").exists() and not kept.exists()


def make_torrent_of(path, file):
    path.parent.mkdir(parents=True, exist_ok=True)
    name = file.name.encode()
    info = b"d6:lengthi%de4:name%d:%s12:piece lengthi16384e6:pieces20:%se" % (
        file.stat().st_size, len(name), name, b"x" * 20)  # fmt: skip
    path.write_bytes(b"d4:info" + info + b"e")


@needs_tools
def test_a_damaged_spare_copy_does_not_stop_the_run(c, s):
    a = s.music_root / "Band" / "Album"
    tone(a / "01.flac")
    mp3 = tone(a / "01.mp3")
    p = Pipeline(s, "Band", Options(), say=lambda m: None, lookups=NoNet())
    mp3.write_bytes(mp3.read_bytes()[:3000] + os.urandom(20000))
    alac = a / "02.m4a"
    alac.write_bytes(os.urandom(5000))
    note = p.step_decode()
    assert not alac.exists() and "spare cop" in note


# --- lossless from an MP3 ---------------------------------------------------------------------------


def noise(path, seconds=64, rate=44100):
    """Pink-ish noise that reaches the top, as music on a CD does."""
    path.parent.mkdir(parents=True, exist_ok=True)
    x = np.random.default_rng(1).normal(0, 4000, (seconds * rate, 2)).astype("<i2")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "s16le", "-ar", str(rate), "-ac", "2", "-i", "-", str(path)],
                   input=x.tobytes(), check=True)  # fmt: skip
    return path


def through_mp3(src, dst, rate="128k"):
    mid = src.with_suffix(".mp3")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(src), "-b:a", rate, str(mid)], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(mid), str(dst)], check=True)
    os.unlink(mid)
    return dst


@needs_tools
def test_a_flac_made_from_an_mp3_is_told_from_a_real_one(tmp_path):
    real = noise(tmp_path / "real.flac")
    assert fakes.look(str(real))["cut"] is False
    for rate in ("128k", "192k", "320k"):
        assert fakes.look(str(through_mp3(real, tmp_path / f"{rate}.flac", rate)))["cut"], rate
    assert fakes.look(str(through_mp3(real, tmp_path / "x.flac")).replace("x.flac", "none.flac")) is None
    assert fakes.look(str(noise(tmp_path / "short.flac", 20))) is None


@needs_tools
def test_a_release_of_them_waits_with_its_spectrogram(c, s):
    real = noise(s.music_root / "Band" / "Good" / "01.flac")
    (s.music_root / "Band" / "Bad").mkdir()
    fake = through_mp3(real, s.music_root / "Band" / "Bad" / "01.flac")
    p = Pipeline(s, "Band", Options(), say=lambda m: None, lookups=NoNet())
    p.conn = c
    assert p.step_spectrum() == "1 releases may be made from MP3s"
    held = read_held(p.held_path)
    assert list(held) == [str(fake.parent)] and "1 of 1 lossless files" in held[str(fake.parent)]["why"]
    units, _, _, waits = p.sort()
    assert units == [str(real.parent)] and list(waits) == [str(fake.parent)]
    p.step_park()  # a real run imports the good one first
    assert cards.make(c, s, "Band", identify=False)["cards"] == 2
    row = c.execute("SELECT id, facts FROM albums WHERE name = 'Bad'").fetchone()
    held = json.loads(row["facts"])["held"]
    assert held["kind"] == "spectrum" and os.path.getsize(held["files"][0]["picture"]) > 1000
    from fastapi.testclient import TestClient

    from yamlo.web import create_app

    with TestClient(create_app(s)) as web:
        page = web.get("/review?artist=Band").text
        assert "possibly made from an MP3" in page and f"/api/v1/albums/{row['id']}/spectrum/0" in page
        assert web.get(f"/api/v1/albums/{row['id']}/spectrum/0").headers["content-type"] == "image/png"
        assert web.get(f"/api/v1/albums/{row['id']}/spectrum/1").status_code == 404
