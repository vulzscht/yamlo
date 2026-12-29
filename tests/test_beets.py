"""beets: the plugins' pure parts, the rendered config, an as-is import with
the plugins (offline), and the files around an import."""

import csv
import hashlib
import os
import shutil
import subprocess

import pytest

from yamlo import db, fixtures
from yamlo import library_files as lf
from yamlo.beets import OVERLAYS, Beets
from yamlo.beetsplug import keepextras, pressings

TOOLS = all(shutil.which(t) for t in ("ffmpeg", "ffprobe", "flac", "beet"))
needs_tools = pytest.mark.skipif(not TOOLS, reason="needs ffmpeg, flac and beet (the image has them)")
OFFLINE = ["inline", "pressings", "movelog", "filetote", "ownextras", "keepextras", "sides", "apart"]


# --- the plugins' pure parts ---------------------------------------------------


@pytest.mark.parametrize(
    "name, hints",
    [
        ("Album (Universal Russia 2002)", {"label": "Universal", "country": "RU", "year": 2002}),
        ("Album (74321 75819 2)", {"catalognum": "74321 75819 2"}),
        (
            "Album (2008 Japan SHM-CD UICY-91069)",
            {"catalognum": "UICY-91069", "country": "JP", "media": "SHM-CD", "year": 2008},
        ),  # fmt: skip
        ("Album (Remastered 2011)", {"year": 2011}),
        ("Album (Live at Wacken 2002)", {}),
        ("Album", {}),
    ],
)
def test_folder_hints(name, hints):
    assert pressings.folder_hints(name) == hints


class Item:
    def __init__(self, fmt, bitdepth=16, samplerate=44100, bitrate=0):
        self.format, self.bitdepth, self.samplerate, self.bitrate = fmt, bitdepth, samplerate, bitrate


def test_quality_and_better():
    flac16, flac24 = [Item("FLAC")], [Item("FLAC", bitdepth=24, samplerate=96000)]
    mp3_192, mp3_320 = [Item("MP3", bitrate=192000)], [Item("MP3", bitrate=320000)]
    assert pressings.better(pressings.quality(flac16), pressings.quality(mp3_320))
    assert pressings.better(pressings.quality(flac24), pressings.quality(flac16))
    assert pressings.better(pressings.quality(mp3_320), pressings.quality(mp3_192))  # 320 >= 1.25 x 192
    assert not pressings.better(pressings.quality(mp3_192), pressings.quality([Item("MP3", bitrate=160000)]))


def bencode(x) -> bytes:
    if isinstance(x, int):
        return b"i%de" % x
    if isinstance(x, str):
        x = x.encode()
    if isinstance(x, bytes):
        return b"%d:%s" % (len(x), x)
    if isinstance(x, list):
        return b"l" + b"".join(bencode(v) for v in x) + b"e"
    return b"d" + b"".join(bencode(k) + bencode(v) for k, v in sorted(x.items())) + b"e"


def make_torrent(path, name, files):
    info = {"name": name, "piece length": 16384, "pieces": b"",
            "files": [{"length": 1, "path": [f]} for f in files]}  # fmt: skip
    path.write_bytes(bencode({"announce": "http://tracker.invalid/", "info": info}))
    return hashlib.sha1(bencode(info)).hexdigest()


def test_read_torrent(tmp_path):
    h = make_torrent(tmp_path / "x.torrent", "Album", ["01.flac", "02.flac"])
    assert keepextras.read_torrent(str(tmp_path / "x.torrent")) == (h, "Album", ["Album", "01.flac", "02.flac"])
    (tmp_path / "bad.torrent").write_bytes(b"not bencode")
    assert keepextras.read_torrent(str(tmp_path / "bad.torrent")) is None


# --- config ---------------------------------------------------------------------


def test_config_and_overlays_written(tmp_path):
    import yaml

    b = Beets(str(tmp_path / "beets"), str(tmp_path / "library"), torrents_dir=str(tmp_path / "t"))
    cfg = yaml.safe_load(open(b.config_dir + "/config.yaml"))
    assert cfg["directory"] == str(tmp_path / "library")
    assert cfg["fetchart"]["sources"] == ["filesystem", "coverart"]  # never a title search
    assert os.path.isdir(cfg["pluginpath"][0]) and "pressings.py" in os.listdir(cfg["pluginpath"][0])
    for name in OVERLAYS:
        assert os.path.exists(b.overlay(name))
    assert yaml.safe_load(open(b.overlay("intake")))["import"]["hardlink"] is True


# --- an import, offline ------------------------------------------------------------


@pytest.fixture
def setup(tmp_path):
    music = tmp_path / "music"
    src = music / "Fixture Artist" / "2009 - Two Discs"
    fixtures._tracks(src / "CD1", "flac", fixtures.FLAC, fixtures.TRACKS[:2], album=src.name)
    fixtures._tracks(src / "CD2", "flac", fixtures.FLAC, fixtures.TRACKS[2:], album=src.name)
    (src / "CD1" / "rip.log").write_text("log")
    (src / "Scans").mkdir()
    (src / "Scans" / "back.jpg").write_bytes(b"\xff\xd8\xff\xe0 not really a jpeg")
    infohash = make_torrent(music / "Fixture Artist" / "two discs.torrent", "2009 - Two Discs", ["01 One.flac"])
    b = Beets(str(tmp_path / "beets"), str(tmp_path / "library"), music_root=str(music),
              torrents_dir=str(tmp_path / "torrents"), plugins=OFFLINE)  # fmt: skip
    return music, src, b, infohash, tmp_path


@needs_tools
def test_as_is_import_moves_logs_and_keeps_extras(setup):
    music, src, b, infohash, tmp = setup
    man = str(tmp / "work" / "manifest.tsv")
    assert lf.manifest(list(lf.walk([str(src)])), man) == 3
    moves = str(tmp / "work" / "moves.tsv")
    r = b.import_folders([str(src)], overlay="move", logs={"movelog": moves}, as_is=True, flat=True,
                         sets={"wave": "test"})  # fmt: skip
    assert r.returncode == 0, r.stderr[-500:]
    moved = lf.read_moves(moves)
    assert len(moved) == 3 and all(d.startswith(str(tmp / "library")) for d in moved.values())
    rows = lf.check(man, moves, str(tmp / "work" / "check.tsv"))
    assert [p for _, _, p in rows] == ["", "", ""]
    album_dir = os.path.dirname(next(iter(moved.values())))
    assert os.path.basename(album_dir) == "2009 - Two Discs"
    # filetote takes what lies beside the audio; the scans in the album folder
    # above the disc folders are the extras step's
    lf.extras(moves, [str(music)], str(tmp / "work" / "extras.tsv"))
    tree = " | ".join(sorted(os.path.relpath(os.path.join(dp, f), tmp) for dp, _, fs in os.walk(tmp) for f in fs))
    # the rip log came along with filetote, the scan with the extras step
    assert any(f == "rip.log" for _, _, fs in os.walk(os.path.join(album_dir, "rip")) for f in fs), tree
    assert any(f == "back.jpg" for _, _, fs in os.walk(os.path.join(album_dir, "artwork")) for f in fs), tree
    # keepextras kept the torrent above the album
    assert (tmp / "torrents" / f"{infohash}.torrent").exists()
    q = b.run(["ls", "-a", "-f", "$torrents $wave", "torrents::."])
    assert q.stdout.strip() == f"{infohash} test"


@needs_tools
@pytest.mark.parametrize(
    "state, there, folder",
    [
        ("there", ["2009 - Title_"], "2009 - Title_ [AB_1]"),
        ("there", ["2009 - Title_", "2009 - Title_ [AB_1]"], "2009 - Title_ [AB_1] (2)"),
        ("there", ["2009 - Another"], "2009 - Title_"),
        ("undone", ["2009 - Title_"], "2009 - Title_"),
    ],
)
def test_tracks_stay_out_of_a_whole_albums_folder(tmp_path, state, there, folder):
    src = tmp_path / "in" / "tracks"
    fixtures._tracks(src, "flac", fixtures.FLAC, fixtures.TRACKS, album="Title?")
    for f in sorted(src.iterdir()):
        subprocess.run(["metaflac", "--set-tag=ORIGINALDATE=2009", "--set-tag=ALBUMARTIST=Somebody",
                        "--set-tag=CATALOGNUMBER=AB/1", str(f)], check=True)  # fmt: skip
    app = tmp_path / "app.db"
    conn = db.open_db(app)
    whole = [str(tmp_path / "library" / "Somebody" / n) for n in there]
    for w in whole:
        os.makedirs(w)
        with open(os.path.join(w, "cover.jpg"), "w") as fh:
            fh.write("the whole album's")
        conn.execute("INSERT INTO wholes (folder, state, added, updated) VALUES (?, ?, '', '')", (w, state))
    conn.commit()
    conn.close()
    b = Beets(str(tmp_path / "beets"), str(tmp_path / "library"), plugins=OFFLINE, app_db=str(app))
    r = b.import_folders([str(src)], overlay="move", as_is=True)
    assert r.returncode == 0, r.stderr[-800:]
    dirs = {os.path.dirname(p) for p in b.run(["ls", "-f", "$path"]).stdout.splitlines()}
    assert [os.path.relpath(d, tmp_path / "library" / "Somebody") for d in dirs] == [folder]
    # and it stays where it is when beets files it again
    assert b.run(["move"]).returncode == 0
    assert {os.path.dirname(p) for p in b.run(["ls", "-f", "$path"]).stdout.splitlines()} == dirs


@needs_tools
def test_check_reports_a_changed_file(setup):
    music, src, b, _, tmp = setup
    man = str(tmp / "manifest.tsv")
    lf.manifest(list(lf.walk([str(src)])), man)
    moves = str(tmp / "moves.tsv")
    b.import_folders([str(src)], logs={"movelog": moves}, as_is=True, flat=True)
    dst = next(iter(lf.read_moves(moves).values()))
    fixtures.tone(dst + ".other.flac", 1.0, 999, fixtures.FLAC)
    os.replace(dst + ".other.flac", dst)
    problems = {d: p for _, d, p in lf.check(man, moves, str(tmp / "check.tsv"))}
    assert problems[dst].startswith("audio differs")


# --- files around an import (no beets) -----------------------------------------


def test_album_units(tmp_path):
    root = tmp_path / "Artist"
    for p in ("A/01.flac", "B/CD1/01.flac", "B/CD2/01.flac", "C/sub/01.mp3"):
        (root / p).parent.mkdir(parents=True, exist_ok=True)
        (root / p).write_bytes(b"x")
    os.link(root / "A" / "01.flac", tmp_path / "elsewhere.flac")
    units, loose, linked = lf.album_units([str(root)])
    assert units == [str(root / "B"), str(root / "C" / "sub")]
    assert list(linked) == [str(root / "A")] and loose == []
    (root / "loose.mp3").write_bytes(b"x")
    assert lf.album_units([str(root)])[1] == [str(root)]


def test_extras_are_placed_once(tmp_path):
    src, dest = tmp_path / "src" / "Album", tmp_path / "lib" / "Album"
    (src / "rip").mkdir(parents=True)
    (src / "rip" / "x.log").write_text("log")  # left from an earlier import
    (src / "cover2.jpg").write_bytes(b"x")
    dest.mkdir(parents=True)
    moves = tmp_path / "moves.tsv"
    with open(moves, "w", encoding="utf-8", newline="") as fh:
        csv.writer(fh, delimiter="\t").writerow(["t", "item_moved", str(src / "01.flac"), str(dest / "01.flac")])
    c = lf.extras(str(moves), [str(tmp_path / "src")], str(tmp_path / "extras.tsv"))
    assert c["moved"] == 2
    assert (dest / "rip" / "x.log").exists() and not (dest / "rip" / "rip").exists()
    assert (dest / "artwork" / "cover2.jpg").exists()
    assert lf.extras(str(moves), [str(tmp_path / "src")], str(tmp_path / "extras.tsv")) == {}


def test_torrents_into_the_store(tmp_path):
    h = make_torrent(tmp_path / "a.torrent", "A", ["01.flac"])
    c = lf.torrents([str(tmp_path)], str(tmp_path / "store"))
    assert c == {"copied, no album": 1} and (tmp_path / "store" / f"{h}.torrent").exists()
    assert lf.torrents([str(tmp_path)], str(tmp_path / "store"))["already copied"] >= 1


def test_normalise_outputs_for_the_manifest(tmp_path):
    out = tmp_path / "a.flac"
    out.write_bytes(b"x")
    done = tmp_path / "done.tsv"
    with open(done, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, delimiter="\t")
        w.writerow(["t", "split", "d", "img.flac", "ok", "1", f'["{out}", "{tmp_path}/cover.jpg"]', "[]", ""])
        w.writerow(["t", "split", "d", "bad.flac", "failed", "1", "[]", "[]", "x"])
    assert lf.normalise_outputs(str(done)) == [str(out)]
