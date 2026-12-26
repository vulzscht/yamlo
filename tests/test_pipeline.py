"""yamlo artist: a plan that writes nothing, the space floor, the lock, park
and tidy, rule 14 after an import, and the fixture artist through every
step offline."""

import csv
import json
import os
import shutil

import pytest
from test_beets import OFFLINE, make_torrent

from yamlo import fixtures
from yamlo import library_files as lf
from yamlo.pipeline import Locked, Options, Pipeline, lock, read_held, run_artist
from yamlo.settings import Settings

TOOLS = all(shutil.which(t) for t in ("ffmpeg", "ffprobe", "flac", "wavpack", "wvunpack", "beet"))
needs_tools = pytest.mark.skipif(not TOOLS, reason="needs ffmpeg, flac, wavpack and beet (the image has them)")


def settings_for(tmp, **kw) -> Settings:
    base = dict(
        data_dir=tmp / "data", beets_library=None, music_root=tmp / "music", host="127.0.0.1", port=0,
        worker_stale_seconds=60, worker_poll_seconds=0.01, work_dir=tmp / "work", library_dir=tmp / "library",
        inbox_dir=tmp / "inbox", beets_dir=tmp / "beets", torrents_dir=tmp / "torrents", min_free_bytes=0,
        workers=2, scratch_dir=tmp / "scratch",
    )  # fmt: skip
    base.update(kw)
    return Settings(**base)


def listing(root) -> dict[str, tuple[int, int]]:
    out = {}
    for dp, dns, fns in os.walk(root):
        for n in dns + fns:
            p = os.path.join(dp, n)
            st = os.lstat(p)
            out[p] = (st.st_size if n in fns else 0, st.st_mtime_ns)
    return out


def rows(path) -> list[list[str]]:
    with open(path, encoding="utf-8") as fh:
        return list(csv.reader(fh, delimiter="\t"))


class NoNet:
    """Lookups that find nothing: the run stays offline."""

    def releases_for_toc(self, *a):
        return set(), False

    def releases_for_barcode(self, *a):
        return set()

    def releases_for_catno(self, *a):
        return set()

    def release(self, *a):
        return set(), ""


# --- a plan ---------------------------------------------------------------------


@needs_tools
def test_plan_writes_nothing_under_the_music_root(tmp_path):
    artist = fixtures.make(tmp_path / "music")
    before = listing(tmp_path / "music")
    (tmp_path / "torrents").mkdir()
    out = tmp_path / "plan"
    status = run_artist(settings_for(tmp_path), str(artist), Options(plan=True), out=str(out), say=lambda m: None)
    assert listing(tmp_path / "music") == before
    # the truncated FLAC would stop the run at decode; the plan goes on
    assert status == "would stop:decode"
    stop = [r for r in rows(out / "decode.tsv")[1:] if r[3] == "stop"]
    assert [os.path.basename(r[0]) for r in stop] == ["01 One.flac"] and "Damaged" in stop[0][0]
    ops = json.load(open(out / "normalise" / "plan.json"))
    assert not [o for o in ops if o["op"] == "split"]  # a disc in one file is never cut
    assert [r[0] for r in rows(out / "beets" / "linked.tsv")[1:]] == [str(artist / "2008 - Linked")]
    # 2004's ALACs sit beside sound FLACs; in 2005 only the twins of the
    # sound FLACs would go, the damaged one's twin stays
    twins = rows(out / "alac-twins.tsv")
    assert {r[1] for r in twins} == {"would delete"}
    assert sorted({os.path.relpath(r[2], artist) for r in twins}) == [
        "2004 - Twins/01 One.m4a", "2004 - Twins/02 Two.m4a", "2004 - Twins/03 Three.m4a",
        "2005 - Damaged Twins/02 Two.m4a", "2005 - Damaged Twins/03 Three.m4a",
    ]  # fmt: skip
    status_json = json.load(open(out / "status.json"))
    assert status_json["plan"] and status_json["stops"][0].startswith("decode:")
    assert not (tmp_path / "music" / "_yamlo").exists()


def test_plan_refuses_an_output_under_the_music_root(tmp_path):
    (tmp_path / "music" / "A").mkdir(parents=True)
    with pytest.raises(SystemExit):
        Pipeline(settings_for(tmp_path, work_dir=None), "A", Options(plan=True))  # <music>/_yamlo


def test_space_floor_stops_before_anything(tmp_path):
    a = tmp_path / "music" / "A" / "Album"
    a.mkdir(parents=True)
    (a / "01.flac").write_bytes(b"x")
    s = settings_for(tmp_path, min_free_bytes=10**18)
    assert run_artist(s, "A", Options(), say=lambda m: None) == "stopped:decode"
    st = json.load(open(tmp_path / "work" / "A" / "status.json"))
    assert st["note"].startswith("space:")
    assert (a / "01.flac").read_bytes() == b"x"


def test_lock_is_held_and_can_be_stolen(tmp_path):
    p = lock(str(tmp_path), "A")
    with pytest.raises(Locked):
        lock(str(tmp_path), "B")
    assert lock(str(tmp_path), "B", steal=True) == p
    assert open(p).read().startswith("B\t")


# --- park, tidy ---------------------------------------------------------------------


def test_park_moves_an_album_and_its_torrent(tmp_path):
    share = tmp_path / "music"
    album = share / "A" / "Album"
    album.mkdir(parents=True)
    (album / "01.flac").write_bytes(b"x")
    make_torrent(share / "A" / "album.torrent", "Album", ["01.flac"])
    make_torrent(share / "A" / "other.torrent", "Elsewhere", ["01.flac"])
    inbox = tmp_path / "inbox"
    log = tmp_path / "parked.tsv"
    c = lf.park([str(album)], str(share / "A"), str(share), str(inbox), str(log), apply=False)
    assert c == {"album": 1, "torrent": 1} and album.exists()
    c = lf.park([str(album)], str(share / "A"), str(share), str(inbox), str(log))
    assert (inbox / "A" / "Album" / "01.flac").exists() and (inbox / "A" / "album.torrent").exists()
    assert (share / "A" / "other.torrent").exists()
    album.mkdir()
    with pytest.raises(FileExistsError):
        lf.park([str(album)], str(share / "A"), str(share), str(inbox), str(log))


def test_tidy_removes_empty_folders_and_lists_torrents(tmp_path):
    root = tmp_path / "A"
    (root / "Gone" / "@eaDir").mkdir(parents=True)
    (root / "Gone" / ".DS_Store").write_bytes(b"x")
    (root / "Waits").mkdir()
    (root / "Waits" / "01.flac").write_bytes(b"x")
    store = tmp_path / "store"
    store.mkdir()
    h = make_torrent(root / "waits.torrent", "Waits", ["01.flac"])
    shutil.copy(root / "waits.torrent", store / f"{h}.torrent")
    # its content was imported (gone), and no audio is left beside it
    (root / "Other").mkdir()
    h2 = make_torrent(root / "Other" / "done.torrent", "Done", ["01.flac"])
    shutil.copy(root / "Other" / "done.torrent", store / f"{h2}.torrent")
    c = lf.tidy([str(root)], str(store), str(tmp_path / "out"), apply=False)
    # @eaDir is listed, then the folder it empties
    assert c["empty folders, would remove"] == 2 and (root / "Gone").exists()
    c = lf.tidy([str(root)], str(store), str(tmp_path / "out"))
    assert not (root / "Gone").exists() and root.exists()
    assert c["content-waits"] == 1 and c["redundant"] == 1
    assert (root / "Other" / "done.torrent").exists()  # deleted only by a person


# --- rule 14 --------------------------------------------------------------------------


def test_counts_find_a_file_left_behind(tmp_path, monkeypatch):
    s = settings_for(tmp_path)
    src = tmp_path / "music" / "A" / "Album"
    src.mkdir(parents=True)
    p = Pipeline(s, "A", Options(), say=lambda m: None)
    lib = tmp_path / "library" / "A" / "Album"
    lib.mkdir(parents=True)
    moves = []
    for n in ("01.flac", "02.flac"):
        (lib / n).write_bytes(b"x")
        moves.append(["t", "item_moved", str(src / n), str(lib / n)])
    (src / "03.flac").write_bytes(b"x")  # the tagger left it
    with open(p.moves, "w", encoding="utf-8", newline="") as fh:
        csv.writer(fh, delimiter="\t").writerows(moves)
    p.before = {str(src): 3}
    monkeypatch.setattr(Pipeline, "track_numbers", lambda self, album: [(1, 1), (1, 1)])
    problems = p.counts()
    assert any("3 files before, 2 moved out" in x for x in problems)
    assert any("1 files left behind" in x for x in problems)
    assert any("repeat" in x for x in problems)


# --- every step, offline ---------------------------------------------------------------


@needs_tools
def test_fixture_artist_end_to_end(tmp_path):
    artist = fixtures.make(tmp_path / "music")
    h = make_torrent(artist / "image album.torrent", "2001 - Image Album", ["image.flac"])
    s = settings_for(tmp_path)
    opts = Options(as_is=True, plugins=OFFLINE, sets={"wave": "test"})
    say = lambda m: None  # noqa: E731
    # the truncated FLAC stops the run before the images are split
    assert run_artist(s, "Fixture Artist", opts, say=say, lookups=NoNet()) == "stopped:decode"
    assert (artist / "2001 - Image Album" / "image.flac").exists()
    assert not (tmp_path / "work" / "lock").exists()
    # a person deals with it; the run starts again
    shutil.rmtree(artist / "2005 - Damaged Twins")
    status = run_artist(s, "Fixture Artist", opts, say=say, lookups=NoNet())
    out = tmp_path / "work" / "Fixture Artist"
    log = open(sorted(out.glob("run-*.log"))[-1]).read()
    assert status == "ok", log[-3000:]
    # no disc was cut: with no release found, each waits as it is
    assert not (out / "normalise" / "originals" / "Fixture Artist" / "2001 - Image Album").exists()
    held = {os.path.basename(u): h["kind"] for u, h in read_held(str(out / "beets" / "held.tsv")).items()}
    assert held == {"2001 - Image Album": "no-match", "2002 - WavPack Image": "no-match",
                    "2003 - MP3 Image": "cannot-play", "2007 - Placeholder Cue": "no-match"}  # fmt: skip
    assert (tmp_path / "inbox" / "Fixture Artist" / "2001 - Image Album" / "image.flac").exists()
    # every moved file checked clean, and as many out as in
    checked = rows(out / "beets" / "check.tsv")[1:]
    assert checked and all(r[2] == "" for r in checked), checked
    assert rows(out / "beets" / "counts.tsv") == []
    # 2004's ALAC twins went before the import: only its FLACs landed
    landed = [r[1] for r in checked]
    assert not any(x.endswith(".m4a") for x in landed)
    assert sum("Twins" in x for x in landed) == 3
    # the hard-linked album stays, alone
    left = sorted(os.path.relpath(os.path.join(dp, f), artist) for dp, _, fs in os.walk(artist) for f in fs
                  if f.endswith((".flac", ".mp3", ".wv", ".m4a")))  # fmt: skip
    assert left == ["2008 - Linked/01 One.flac"]
    # the torrent went into the store with its album
    assert (tmp_path / "torrents" / f"{h}.torrent").exists()
    st = json.load(open(out / "status.json"))
    assert st["status"] == "ok" and "1 audio files still in the folder" in st["note"]
