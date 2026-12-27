"""Re-match and split albums: the diff of an album against a release, a
re-match in place offline (extras kept un-nested, audio unchanged), the
split-albums report on a small beets library, the album-artist fix through
the guarded write, and their API (a write token may re-match)."""

import csv
import json
import os
import sqlite3

import pytest
from fastapi.testclient import TestClient
from test_beets import OFFLINE
from test_pipeline import needs_tools, settings_for

from yamlo import beets as ybeets
from yamlo import db, fixtures, library, rematch, splits, tasks, tokens
from yamlo.audio import audio_hash
from yamlo.pipeline import lock_holder, make_beets
from yamlo.web import create_app
from yamlo.worker import Worker

ME = {"x-authentik-username": "alice"}
REL = "bbbbbbbb-1111-2222-3333-444444444444"
UNKNOWN = "cccccccc-1111-2222-3333-444444444444"


def track(n, title, secs):
    return {"id": f"rt-{n}-{title}", "position": n, "number": str(n), "title": title, "length": int(secs * 1000),
            "recording": {"id": f"rec-{title}", "title": title, "length": int(secs * 1000)}}  # fmt: skip


# a release as MusicBrainz answers it (the parts the diff and the test source read)
RELEASE = {
    "id": REL, "title": "Album (Remaster)", "date": "1999-04-01", "country": "XE", "status": "Official",
    "artist-credit": [{"name": "Tone Maker", "joinphrase": "", "artist": {"id": "artist-1", "name": "Tone Maker"}}],
    "media": [{"position": 1, "format": "CD", "tracks": [track(1, "One", 4.0), track(2, "Two (Remix)", 5.5),
                                                          track(3, "Three", 3.2)]}],
}  # fmt: skip

# a metadata source for beets that answers one release from a JSON file, so
# `import --search-id` runs offline
PLUGIN = """
import json

from beets.autotag.hooks import AlbumInfo, TrackInfo
from beets.metadata_plugins import MetadataSourcePlugin


class FakeRelease(MetadataSourcePlugin):
    def __init__(self):
        super().__init__()
        self.config.add({"file": "", "data_source_mismatch_penalty": 0.0})

    def album_for_id(self, album_id):
        with open(self.config["file"].as_filename(), encoding="utf-8") as fh:
            rel = json.load(fh)
        if album_id != rel["id"]:
            return None
        artist = rel["artist-credit"][0]["name"]
        tracks, index = [], 0
        for m in rel["media"]:
            for t in m["tracks"]:
                index += 1
                tracks.append(TrackInfo(title=t["title"], track_id=t["recording"]["id"], release_track_id=t["id"],
                                        length=t["length"] / 1000, index=index, medium=m["position"],
                                        medium_index=t["position"], medium_total=len(m["tracks"]), artist=artist,
                                        data_source="FakeRelease"))
        return AlbumInfo(tracks, album=rel["title"], album_id=rel["id"], artist=artist, artist_id="artist-1",
                         mediums=len(rel["media"]), year=1999, data_source="FakeRelease")

    def track_for_id(self, track_id):
        return None

    def candidates(self, items, artist, album, va_likely):
        return []

    def item_candidates(self, item, artist, title):
        return []
"""


@pytest.fixture
def offline_release(tmp_path, monkeypatch):
    plugdir = tmp_path / "plugins"
    plugdir.mkdir()
    (plugdir / "fakerelease.py").write_text(PLUGIN)
    relfile = tmp_path / "release.json"
    relfile.write_text(json.dumps(RELEASE))
    base = ybeets.base_config

    def config(*a, **kw):
        cfg = base(*a, **kw)
        cfg["pluginpath"] = [*cfg["pluginpath"], str(plugdir)]
        cfg["plugins"] = [*cfg["plugins"], "fakerelease"]
        cfg["fakerelease"] = {"file": str(relfile)}
        return cfg

    monkeypatch.setattr(ybeets, "base_config", config)
    return relfile


def small_library(path, albums, items):
    """A beets-like database: albums (id, album, albumartist, mb_albumid,
    year), items (id, album_id, path, title, artist, albumartist, track,
    disc, length)."""
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE albums (id INTEGER PRIMARY KEY, album TEXT, albumartist TEXT, mb_albumid TEXT,"
                 " year INTEGER)")  # fmt: skip
    conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, album_id INTEGER, path BLOB, title TEXT, artist TEXT,"
                 " albumartist TEXT, track INTEGER, disc INTEGER, length REAL)")  # fmt: skip
    conn.executemany("INSERT INTO albums VALUES (?, ?, ?, ?, ?)", albums)
    conn.executemany("INSERT INTO items (album_id, path, title, artist, albumartist, track, disc, length)"
                     " VALUES (?, ?, ?, ?, ?, ?, ?, ?)", [(a, p.encode(), *rest) for a, p, *rest in items])  # fmt: skip
    conn.commit()
    conn.close()
    return path


def three_tracks(album_id=1, folder="/lib/A/Album", aa="Fixture Artist"):
    return [(album_id, f"{folder}/0{n} {t}.flac", t, "Fixture Artist", aa, n, 1, s)
            for n, (t, s) in enumerate([("One", 4.0), ("Two", 5.6), ("Three", 9.9)], 1)]  # fmt: skip


# --- no tools needed --------------------------------------------------------------------------


def test_the_diff_of_an_album_against_a_release(tmp_path):
    lib = small_library(tmp_path / "library.db", [(1, "Album", "Fixture Artist", "old-id", 1999)], three_tracks())
    conn = library.connect_ro(lib)
    a = library.album(conn, 1)
    conn.close()
    assert a["folder"] == "/lib/A/Album" and a["tracks"] == 3 and a["items"][0]["path"].endswith("01 One.flac")
    d = rematch.diff(a, RELEASE)
    assert d["count"] == {"album": 3, "release": 3} and d["discs"] == {"album": 1, "release": 1}
    assert (d["titles_differ"], d["lengths_differ"], d["missing"], d["extra"]) == (1, 1, 0, 0)
    two, three = d["tracks"][1], d["tracks"][2]
    assert two["title_differs"] and not two["length_differs"] and two["delta"] == 0.1
    assert three["length_differs"] and three["delta"] == 6.7 and not three["title_differs"]
    assert d["release"]["artist"] == "Tone Maker" and d["release"]["media"] == ["CD"] and not d["same_release"]
    # a release of two media with a fourth track: one missing here, discs differ
    two_media = {
        **RELEASE,
        "media": [*RELEASE["media"], {"position": 2, "format": "CD", "tracks": [track(1, "Four", 3)]}],
    }
    d = rematch.diff(a, two_media)
    assert (d["missing"], d["discs"]["release"], d["tracks"][3]["item"]) == (1, 2, None)
    assert d["tracks"][3]["release"] == {"disc": 2, "track": 1, "title": "Four", "seconds": 3.0}
    # a DVD of clips beside the CD, and a data track: beets imports neither, so neither is missing
    clip = track(1, "One (clip)", 4.0)
    clip["recording"]["video"] = True
    with_dvd = {
        **RELEASE,
        "media": [
            {**RELEASE["media"][0], "tracks": [*RELEASE["media"][0]["tracks"], track(4, rematch.DATA_TRACK, 1)]},
            {"position": 2, "format": "DVD-Video", "tracks": [clip]},
        ],
    }
    d = rematch.diff(a, with_dvd)
    assert (d["count"], d["discs"], d["missing"]) == ({"album": 3, "release": 3}, {"album": 1, "release": 1}, 0)
    assert d["release"]["media"] == ["CD"]


def test_an_album_that_is_a_part_of_its_release_pairs_by_track_number(tmp_path):
    from yamlo import suspects

    # the last two of a five-track digital release, numbered as on it: 4 and 5
    items = [(1, f"/lib/A/Bonus/0{n} {t}.flac", t, "Fixture Artist", "Fixture Artist", n, 1, s)
             for n, t, s in ((4, "Four (demo)", 3.0), (5, "Five (demo)", 6.0))]  # fmt: skip
    lib = small_library(tmp_path / "library.db", [(1, "Bonus", "Fixture Artist", REL, 1999)], items)
    conn = library.connect_ro(lib)
    a = library.album(conn, 1)
    conn.close()
    five = {**RELEASE, "media": [{"position": 1, "format": "Digital Media", "tracks": [
        *RELEASE["media"][0]["tracks"], track(4, "Four (demo)", 3.0), track(5, "Five (demo)", 6.0)]}]}  # fmt: skip
    d = rematch.diff(a, five)
    assert (d["titles_differ"], d["lengths_differ"], d["missing"], d["extra"]) == (0, 0, 3, 0)
    assert [r["item"]["title"] if r["item"] else None for r in d["tracks"]] == [None, None, None, *(
        "Four (demo)", "Five (demo)")]  # fmt: skip
    s = suspects.summary(d)
    assert suspects.part(s) and not suspects.suspect(s)
    # within each medium: the second disc of a two-disc release, numbered 1 and 2 on disc 2
    items = [(1, f"/lib/A/Bonus/2-0{n} {t}.flac", t, "Fixture Artist", "Fixture Artist", n, 2, s)
             for n, t, s in ((1, "Four (demo)", 3.0), (2, "Five (demo)", 6.0))]  # fmt: skip
    lib = small_library(tmp_path / "two.db", [(1, "Bonus", "Fixture Artist", REL, 1999)], items)
    conn = library.connect_ro(lib)
    a = library.album(conn, 1)
    conn.close()
    two = {**RELEASE, "media": [*RELEASE["media"], {"position": 2, "format": "CD", "tracks": [
        track(1, "Four (demo)", 3.0), track(2, "Five (demo)", 6.0)]}]}  # fmt: skip
    d = rematch.diff(a, two)
    assert (d["titles_differ"], d["lengths_differ"], d["missing"], d["extra"]) == (0, 0, 3, 0)
    # other tracks than the release's: still a suspect, whatever the pairing
    others = [track(n, f"X{n}", 60) for n in (1, 2, 3)]
    other = {**RELEASE, "media": [{"position": 1, "format": "CD", "tracks": others}]}
    s = suspects.summary(rematch.diff(a, other))
    assert suspects.suspect(s) and not suspects.part(s)


def test_every_page_says_how_it_works(tmp_path):
    lib = small_library(tmp_path / "library.db", [(1, "Album", "Fixture Artist", REL, 1999)], three_tracks())
    client = TestClient(create_app(settings_for(tmp_path, beets_library=lib)))
    for path in ("/", "/queue", "/review", "/library", "/split-albums", "/doubles", "/covers", "/covers/bulk",
                 "/deletes", "/navidrome", "/settings/tokens"):  # fmt: skip
        r = client.get(path, headers=ME)
        assert r.status_code == 200 and 'class="how"' in r.text and "<ol><li>" in r.text, path


def test_beets_log_says_when_the_album_was_skipped(tmp_path):
    log = tmp_path / "import.log"
    assert not rematch.skipped(str(log))
    log.write_text("import started now\n")
    assert not rematch.skipped(str(log))
    log.write_text("import started now\nskip /lib/A/Album\n")
    assert rematch.skipped(str(log))


def test_release_ids_and_links():
    assert rematch.release_id(REL.upper()) == REL
    assert rematch.release_id(f"https://musicbrainz.org/release/{REL}") == REL
    assert rematch.release_id(f"https://musicbrainz.org/release-group/{REL}") is None
    assert rematch.release_id("not one") is None
    assert rematch.release_id("https://www.discogs.com/release/123456-Some-Band-Some-Album") == "discogs:123456"
    assert rematch.release_id("https://www.discogs.com/ru/release/42") == "discogs:42"
    assert rematch.release_id("discogs:42") == rematch.release_id("[r42]") == "discogs:42"
    assert rematch.release_id("https://www.discogs.com/master/42-x") is None


# a release as Discogs answers it
DISCOGS = {
    "id": 42, "title": "Album (Bootleg)", "year": 2002, "country": "Europe", "uri": "https://www.discogs.com/release/42",
    "artists": [{"name": "Tone Maker", "join": ""}], "labels": [{"name": "Label", "catno": "LBL 001"}],
    "formats": [{"name": "CD"}],
    "tracklist": [{"type_": "heading", "title": "Side A"}] + [
        {"type_": "track", "position": str(n), "title": t, "duration": d}
        for n, (t, d) in enumerate([("One", "0:04"), ("Two (Live)", "0:06"), ("Three", "0:03")], 1)],
}  # fmt: skip


def test_a_discogs_release_in_the_diff_and_why_a_task_would_refuse(tmp_path, monkeypatch):
    from yamlo import net

    lib = small_library(tmp_path / "library.db", [(1, "Album", "Fixture Artist", "old-id", 1999)], three_tracks())
    s = settings_for(tmp_path, beets_library=lib, discogs_token="t")
    client = TestClient(create_app(s))
    monkeypatch.setattr(net, "discogs_release", lambda client, rid, token: DISCOGS if rid == "42" else {})
    r = client.post("/api/v1/library/albums/1/rematch?dry_run=true", json={"release": "https://www.discogs.com/release/42-x"},
                    headers=ME).json()  # fmt: skip
    assert r["release"]["id"] == "discogs:42" and r["release"]["title"] == "Album (Bootleg)"
    assert (r["count"], r["titles_differ"], r["lengths_differ"]) == ({"album": 3, "release": 3}, 1, 1)  # 9.9 s, 3 s
    assert "is not an album folder inside the library folder" in r["refused"]  # /lib/A/Album: not the library here
    r = client.post("/api/v1/library/albums/1/rematch?dry_run=true", json={"release": "discogs:7"}, headers=ME)
    assert (r.status_code, r.json()["rule"]) == (502, "discogs-unreachable")


def test_split_albums_from_a_small_library(tmp_path):
    items = three_tracks(1, "/lib/A/Good")
    items += [(2, "/lib/V/NoAA/01.flac", "x", "Singer One", "", 1, 1, 3.0),
              (2, "/lib/V/NoAA/02.flac", "y", "Singer Two", "", 2, 1, 3.0)]  # fmt: skip
    items += [
        (3, "/lib/B/Mixed/01.flac", "x", "B", "B", 1, 1, 3.0),
        (3, "/lib/B/Mixed/02.flac", "y", "C", "C", 2, 1, 3.0),
    ]
    items += [
        (4, "/lib/S/Shared/01.flac", "x", "S", "S", 1, 1, 3.0),
        (5, "/lib/S/Shared/02.flac", "y", "S", "S", 1, 1, 3.0),
    ]
    albums = [(1, "Good", "Fixture Artist", "m1", 1999), (2, "NoAA", "", None, None), (3, "Mixed", "B", "m3", None),
              (4, "Shared", "S", "m4", None), (5, "Shared", "S", "m5", None)]  # fmt: skip
    lib = small_library(tmp_path / "library.db", albums, items)
    work = tmp_path / "work"
    log = work / "Art" / "beets" / "moves.tsv"
    log.parent.mkdir(parents=True)
    with open(log, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, delimiter="\t")
        w.writerow(["t", "item_moved", "/inbox/Art/F/01.flac", "/lib/X/F/01.flac", "1", ""])
        w.writerow(["t", "item_moved", "/inbox/Art/F/02.flac", "/lib/Y/F/02.flac", "2", ""])
        w.writerow(["t", "item_moved", "/inbox/Art/G/01.flac", "/lib/Z/G/01.flac", "3", ""])
    r = splits.report(lib, str(work))
    by = {a["album"]: a for a in r["albumartist"]}
    assert sorted(by) == [2, 3]
    assert by[2]["suggestion"] == "Various Artists" and "the album has no album artist" in by[2]["why"]
    assert "2 of 2 items have no album artist" in by[2]["why"]
    assert by[3]["suggestion"] == "B" and "2 album artists across the items" in by[3]["why"]
    assert [f["folder"] for f in r["folders"]] == ["/lib/S/Shared"]
    assert [a["id"] for a in r["folders"][0]["albums"]] == [4, 5]
    assert r["parked"] == [{"folder": "/inbox/Art/F", "albums": ["/lib/X/F", "/lib/Y/F"], "log": "Art/beets/moves.tsv"}]
    assert r["counts"] == {"albumartist": 2, "folders": 1, "parked": 1}
    assert "parked" not in splits.report(lib)


def test_the_library_api_and_who_may_rematch(tmp_path, monkeypatch):
    lib = small_library(tmp_path / "library.db", [(1, "Album", "Fixture Artist", "old-id", 1999),
                                                  (2, "Other", "", None, None)],
                        three_tracks() + [(2, "/lib/O/Other/01.flac", "x", "Q", "", 1, 1, 2.0)])  # fmt: skip
    s = settings_for(tmp_path, beets_library=lib)
    client = TestClient(create_app(s))
    conn = db.open_db(s.app_db)
    assert [a["id"] for a in client.get("/api/v1/library/albums", params={"query": "fixture"}).json()] == [1]
    assert [a["id"] for a in client.get("/api/v1/library/albums", params={"query": "/O/Other"}).json()] == [2]
    assert len(client.get("/api/v1/library/albums").json()) == 2
    a = client.get("/api/v1/library/albums/1").json()
    assert a["tracks"] == 3 and a["mb_albumid"] == "old-id" and a["items"][1]["title"] == "Two"
    assert client.get("/api/v1/library/albums/9").json()["rule"] == "no-such-album"
    assert "Library" in client.get("/library", headers=ME).text
    # the dry run: the diff, no task
    monkeypatch.setattr(rematch, "fetch_release", lambda settings, mbid: RELEASE)
    r = client.post("/api/v1/library/albums/1/rematch?dry_run=true", json={"release": REL}, headers=ME)
    assert r.status_code == 200 and r.json()["dry_run"] and r.json()["titles_differ"] == 1
    assert tasks.counts(conn) == {}
    assert client.post("/api/v1/library/albums/1/rematch", json={"release": "x"}, headers=ME).json()["rule"] == (
        "bad-release")  # fmt: skip
    # a read token reads; a write token may re-match (it deletes nothing)
    read, write = tokens.create(conn, "reader", "read"), tokens.create(conn, "agent", "write")
    r = client.post("/api/v1/library/albums/1/rematch", json={"release": REL},
                    headers={"authorization": f"Bearer {read}"})  # fmt: skip
    assert r.status_code == 403
    key = {"authorization": f"Bearer {write}", "idempotency-key": "k1"}
    r = client.post("/api/v1/library/albums/1/rematch", json={"release": REL}, headers=key)
    assert r.status_code == 200, r.text
    tid = r.json()["task"]
    t = tasks.get(conn, tid)
    assert (t["kind"], t["who"], json.loads(t["args"])) == ("rematch", "token:agent", {"album": 1, "release": REL})
    assert client.post("/api/v1/library/albums/1/rematch", json={"release": REL}, headers=key).json() == {
        "task": tid, "replayed": True}  # fmt: skip
    r = client.post("/api/v1/library/albums/1/rematch", json={"release": REL}, headers=ME)
    assert (r.status_code, r.json()["rule"]) == (409, "task-open")
    # split albums and the album-artist fix
    r = client.get("/api/v1/split-albums").json()
    assert [x["album"] for x in r["albumartist"]] == [2] and r["albumartist"][0]["suggestion"] == "Q"
    assert "Other" in client.get("/split-albums", headers=ME).text
    r = client.post("/api/v1/library/albums/2/albumartist?dry_run=true", json={"value": "Q"}, headers=ME).json()
    assert r["items"][0]["changes"] and r["now"] == ""
    r = client.post("/api/v1/library/albums/2/albumartist", json={"value": "Q"}, headers=ME).json()
    assert json.loads(tasks.get(conn, r["task"])["args"]) == {"album": 2, "value": "Q"}


# --- with beets and the audio tools -------------------------------------------------------------


def imported_album(tmp_path, s):
    """One album imported as it is into the library (beets offline): its
    folder and beets' id for it."""
    src = tmp_path / "music" / "A" / "Album"
    fixtures._tracks(src, "flac", fixtures.FLAC)
    b = make_beets(s, str(s.music_root), OFFLINE)
    r = b.import_folders([str(src)], overlay="move", as_is=True, sets={"wave": "test"})
    assert r.returncode == 0, r.stderr[-800:]
    conn = library.connect_ro(b.library_db)
    found = library.search(conn, "Album", base=b.library_dir)
    conn.close()
    assert len(found) == 1 and found[0]["tracks"] == 3
    return b, found[0]["folder"], found[0]["id"]


def hashes(folder):
    from mediafile import MediaFile

    return {MediaFile(os.path.join(folder, f)).track: audio_hash(os.path.join(folder, f))
            for f in os.listdir(folder) if f.endswith(".flac")}  # fmt: skip


def tree(root):
    return sorted(os.path.relpath(os.path.join(dp, f), root) for dp, _, fs in os.walk(root) for f in fs)


@needs_tools
def test_a_rematch_in_place_keeps_extras_flat_and_audio_unchanged(tmp_path, offline_release):
    s = settings_for(tmp_path)
    w = Worker(s, name="w")
    b, folder, aid = imported_album(tmp_path, s)
    before = hashes(folder)
    # the extras of an album in the library; one nested by an earlier re-import
    os.makedirs(os.path.join(folder, "rip", "rip"))
    os.makedirs(os.path.join(folder, "artwork", "Scans"))
    for rel, data in (("rip/rip.log", "log"), ("rip/rip/old.log", "old"), ("artwork/Scans/back.jpg", "back"),
                      ("cover.jpg", "front"), ("info.nfo", "nfo")):  # fmt: skip
        with open(os.path.join(folder, rel), "w") as fh:
            fh.write(data)
    r = b.run(["modify", "-a", "-y", "-M", "-W", f"id:{aid}", f"artpath={os.path.join(folder, 'cover.jpg')}"])
    assert r.returncode == 0, r.stderr
    tid = rematch.queue(w.conn, aid, REL, who="alice", plugins=OFFLINE)
    assert w.run_once() == "done", tasks.get(w.conn, tid)["note"]
    res = json.loads(w.conn.execute("SELECT result FROM task_steps WHERE task_id = ? AND step = 'back'",
                                    (tid,)).fetchone()["result"])  # fmt: skip
    new = str(tmp_path / "library" / "Tone Maker" / "Album (Remaster)")
    assert (res["status"], res["tracks"], res["moved"], res["extras"], res["problems"]) == ("rematched", 3, 3, 5, [])
    assert res["folder_after"] == new and res["folder_before"] == folder and res["cover"] is True
    # the extras under the new folder, flat: rip/rip flattened, nothing nested
    assert tree(new) == ["01 One.flac", "02 Two (Remix).flac", "03 Three.flac", "artwork/Scans/back.jpg",
                         "cover.jpg", "info.nfo", "rip/old.log", "rip/rip.log"]  # fmt: skip
    assert rematch.nested(new) == []
    assert not os.path.exists(tmp_path / "library" / "Fixture Artist")  # the old folder went, empty
    assert not os.path.exists(rematch.aside_dir(folder, tid))
    # the audio as before, each track; beets lists one album of the release
    assert hashes(new) == before
    conn = library.connect_ro(b.library_db)
    a = library.album(conn, res["album_after"], b.library_dir)
    conn.close()
    assert a["mb_albumid"] == REL and a["tracks"] == 3 and a["albumartist"] == "Tone Maker"
    assert {i["albumartist"] for i in a["items"]} == {"Tone Maker"}
    assert a["artpath"] == os.path.join(new, "cover.jpg") and res["artpath"] == a["artpath"]
    ev = w.conn.execute("SELECT who, detail FROM events WHERE kind = 'rematched' AND task_id = ?", (tid,)).fetchone()
    assert ev["who"] == "alice" and json.loads(ev["detail"])["release"] == REL
    assert lock_holder(str(tmp_path / "work")) == ""
    # onto the release it is on already: taken (an album is no double of itself), what was wrong is written again
    r = b.run(["modify", "-y", "-M", "-W", f"album_id:{res['album_after']}", "track:1", "title=Wrong"])
    assert r.returncode == 0, r.stderr
    tid = rematch.queue(w.conn, res["album_after"], REL, who="alice", plugins=OFFLINE)
    assert w.run_once() == "done", tasks.get(w.conn, tid)["note"]
    res = json.loads(w.conn.execute("SELECT result FROM task_steps WHERE task_id = ? AND step = 'back'",
                                    (tid,)).fetchone()["result"])  # fmt: skip
    assert (res["status"], res["folder_after"]) == ("rematched", new) and hashes(new) == before
    assert b.run(["ls", "-f", "$title", f"album_id:{res['album_after']}", "track:1"]).stdout.strip() == "One"
    # with its cover gone, the result says that it has none
    os.rename(os.path.join(new, "cover.jpg"), tmp_path / "cover.jpg")
    tid = rematch.queue(w.conn, res["album_after"], REL, who="alice", plugins=OFFLINE)
    assert w.run_once() == "done", tasks.get(w.conn, tid)["note"]
    res = json.loads(w.conn.execute("SELECT result FROM task_steps WHERE task_id = ? AND step = 'back'",
                                    (tid,)).fetchone()["result"])  # fmt: skip
    assert (res["status"], res["cover"]) == ("rematched", False)
    os.rename(tmp_path / "cover.jpg", os.path.join(new, "cover.jpg"))
    # a release beets does not find: not taken, the task stops, the extras stay where they were
    tid = rematch.queue(w.conn, res["album_after"], UNKNOWN, who="alice", plugins=OFFLINE)
    assert w.run_once() == "stopped"
    assert tasks.get(w.conn, tid)["note"].startswith("not-taken")
    assert tree(new) == ["01 One.flac", "02 Two (Remix).flac", "03 Three.flac", "artwork/Scans/back.jpg",
                         "cover.jpg", "info.nfo", "rip/old.log", "rip/rip.log"]  # fmt: skip
    assert lock_holder(str(tmp_path / "work")) == ""


@needs_tools
def test_a_rematch_onto_a_discogs_release_retags_in_place_with_the_audio_unchanged(tmp_path, monkeypatch):
    from yamlo import net

    monkeypatch.setattr(net, "discogs_release", lambda client, rid, token: DISCOGS)
    s = settings_for(tmp_path, discogs_token="t")
    w = Worker(s, name="w")
    b, folder, aid = imported_album(tmp_path, s)
    before = hashes(folder)
    with open(os.path.join(folder, "cover.jpg"), "w") as fh:
        fh.write("front")
    tid = rematch.queue(w.conn, aid, "discogs:42", who="alice", plugins=OFFLINE)
    assert w.run_once() == "done", tasks.get(w.conn, tid)["note"]
    res = json.loads(w.conn.execute("SELECT result FROM task_steps WHERE task_id = ? AND step = 'back'",
                                    (tid,)).fetchone()["result"])  # fmt: skip
    assert (res["status"], res["tracks"], res["moved"], res["extras"], res["problems"]) == ("rematched", 3, 3, 1, [])
    new = res["folder_after"]
    assert new != folder and sorted(os.listdir(new)) == ["01 One.flac", "02 Two (Live).flac", "03 Three.flac",
                                                         "cover.jpg"]  # fmt: skip
    assert hashes(new) == before
    conn = library.connect_ro(b.library_db)
    a = library.album(conn, res["album_after"], b.library_dir)
    conn.close()
    assert (a["album"], a["albumartist"], a["mb_albumid"], a["attributes"]["discogs_release"]) == (
        "Album (Bootleg)", "Tone Maker", "", "42")  # fmt: skip
    assert [i["title"] for i in a["items"]] == ["One", "Two (Live)", "Three"]
    assert (a["year"], a["original_year"], os.path.basename(new)) == (2002, 2002, "2002 - Album (Bootleg)")
    assert a["label"] == "Label" and a["catalognum"] == "LBL 001"
    # a pressing of an older album: the folder has the album's own year
    monkeypatch.setattr(net, "discogs_release", lambda client, rid, token: {**DISCOGS, "master_year": 1987})
    tid = rematch.queue(w.conn, res["album_after"], "discogs:42", who="alice", plugins=OFFLINE)
    assert w.run_once() == "done", tasks.get(w.conn, tid)["note"]
    res = json.loads(w.conn.execute("SELECT result FROM task_steps WHERE task_id = ? AND step = 'back'",
                                    (tid,)).fetchone()["result"])  # fmt: skip
    new = res["folder_after"]
    assert os.path.basename(new) == "1987 - Album (Bootleg)" and hashes(new) == before
    # a release with another track count: not taken, nothing written, the extras back
    monkeypatch.setattr(
        net, "discogs_release", lambda client, rid, token: {**DISCOGS, "tracklist": DISCOGS["tracklist"][:3]}
    )
    tid = rematch.queue(w.conn, res["album_after"], "discogs:42", who="alice", plugins=OFFLINE)
    assert w.run_once() == "stopped"
    assert tasks.get(w.conn, tid)["note"].startswith("not-taken: the release lists 2 tracks, the album has 3")
    assert sorted(os.listdir(new)) == ["01 One.flac", "02 Two (Live).flac", "03 Three.flac", "cover.jpg"]
    # with keep_titles every title stays; without, what Discogs only spells otherwise stays
    titles = {1: "ONE!", 2: "Uno"}
    tracklist = [{**t, "title": titles.get(n, t["title"])} for n, t in enumerate(DISCOGS["tracklist"])]
    other = {**DISCOGS, "artists": [{"name": "TONE-MAKER", "join": ""}], "year": 0, "tracklist": tracklist}
    monkeypatch.setattr(net, "discogs_release", lambda client, rid, token: other)

    def after(keep):
        tid = rematch.queue(w.conn, res["album_after"], "discogs:42", who="alice", plugins=OFFLINE, **keep)
        assert w.run_once() == "done", tasks.get(w.conn, tid)["note"]
        conn = library.connect_ro(b.library_db)
        a = library.album(conn, res["album_after"], b.library_dir)
        conn.close()
        return a["albumartist"], a["year"], [i["title"] for i in a["items"]]

    assert after({"keep_titles": True}) == ("Tone Maker", 2002, ["One", "Two (Live)", "Three"])
    assert after({}) == ("Tone Maker", 2002, ["One", "Uno", "Three"])
    assert lock_holder(str(tmp_path / "work")) == ""


@needs_tools
def test_a_rematch_refuses_a_folder_shared_with_another_album(tmp_path, offline_release):
    s = settings_for(tmp_path)
    w = Worker(s, name="w")
    b, folder, aid = imported_album(tmp_path, s)
    fixtures._tracks(tmp_path / "stray", "flac", fixtures.FLAC, fixtures.TRACKS[:1])
    os.rename(tmp_path / "stray" / "01 One.flac", os.path.join(folder, "99 Stray.flac"))
    open(os.path.join(folder, "cover.jpg"), "w").write("front")
    tid = rematch.queue(w.conn, aid, REL, who="alice", plugins=OFFLINE)
    assert w.run_once() == "stopped"
    assert "split album" in tasks.get(w.conn, tid)["note"]
    assert os.path.exists(os.path.join(folder, "cover.jpg"))  # nothing moved


@needs_tools
def test_the_album_artist_through_beets_and_the_guarded_write(tmp_path):
    from mediafile import MediaFile

    s = settings_for(tmp_path)
    w = Worker(s, name="w")
    b, folder, aid = imported_album(tmp_path, s)
    files = sorted(os.path.join(folder, f) for f in os.listdir(folder))
    before = {f: audio_hash(f) for f in files}
    # a hard-linked file: refused before anything changes
    os.link(files[0], tmp_path / "seeding.flac")
    tid = splits.queue_set(w.conn, aid, "Tone Maker", who="alice", plugins=OFFLINE)
    assert w.run_once() == "stopped" and "hard-linked" in tasks.get(w.conn, tid)["note"]
    conn = library.connect_ro(b.library_db)
    assert library.album(conn, aid, b.library_dir)["albumartist"] == "Fixture Artist"
    conn.close()
    os.unlink(tmp_path / "seeding.flac")
    tid = splits.queue_set(w.conn, aid, "Tone Maker", who="alice", plugins=OFFLINE)
    assert w.run_once() == "done", tasks.get(w.conn, tid)["note"]
    res = json.loads(w.conn.execute("SELECT result FROM task_steps WHERE task_id = ?", (tid,)).fetchone()["result"])
    assert (res["written"], res["already"], res["refused"]) == (3, 0, [])
    assert all(MediaFile(f).albumartist == "Tone Maker" for f in files)  # the files stay where they were
    assert {f: audio_hash(f) for f in files} == before
    conn = library.connect_ro(b.library_db)
    a = library.album(conn, aid, b.library_dir)
    conn.close()
    assert a["albumartist"] == "Tone Maker" and {i["albumartist"] for i in a["items"]} == {"Tone Maker"}
    with open(tmp_path / "work" / "albumartist" / "tag-writes.tsv", encoding="utf-8") as fh:
        assert len(list(csv.reader(fh, delimiter="\t"))) == 3
    assert w.conn.execute("SELECT 1 FROM events WHERE kind = 'album artist set' AND task_id = ?", (tid,)).fetchone()
    # again: nothing to write
    tid = splits.queue_set(w.conn, aid, "Tone Maker", who="alice", plugins=OFFLINE)
    assert w.run_once() == "done"
    res = json.loads(w.conn.execute("SELECT result FROM task_steps WHERE task_id = ?", (tid,)).fetchone()["result"])
    assert (res["written"], res["already"]) == (0, 3)
    assert lock_holder(str(tmp_path / "work")) == ""


def test_the_library_check_lists_suspects_and_albums_without_a_release(tmp_path, monkeypatch):
    from yamlo import suspects

    lib = small_library(tmp_path / "library.db", [(1, "Album", "Fixture Artist", REL, 1999),
                                                  (2, "Other", "Q", None, None),
                                                  (3, "Fine", "Fixture Artist", UNKNOWN, 2001)],
                        three_tracks() + three_tracks(3, "/lib/A/Fine")
                        + [(2, "/lib/O/Other/01.flac", "x", "Q", "Q", 1, 1, 2.0)])  # fmt: skip
    s = settings_for(tmp_path, beets_library=lib)
    fine = {**RELEASE, "id": UNKNOWN, "media": [{"position": 1, "format": "CD", "tracks": [
        track(1, "One", 4.0), track(2, "Two", 5.6), track(3, "Three", 9.9)]}]}  # fmt: skip
    calls = []
    monkeypatch.setattr(rematch, "fetch_release", lambda st, mbid: calls.append(mbid) or (RELEASE if mbid == REL
                                                                                          else fine))  # fmt: skip
    client = TestClient(create_app(s))
    w = Worker(s, name="w")
    r = client.get("/api/v1/library/suspects").json()
    assert [a["id"] for a in r["as_is"]] == [2] and r["suspects"] == []
    assert r["progress"] == {"checked": 0, "matched": 2, "errors": 0, "task": None}
    t = client.post("/api/v1/library/check", json={}, headers=ME).json()["task"]
    assert client.post("/api/v1/library/check", json={}, headers=ME).json()["rule"] == "task-open"
    assert w.run_once() == "done" and tasks.get(w.conn, t)["state"] == "done"
    r = client.get("/api/v1/library/suspects").json()
    # album 1: "Two" against "Two (Remix)", and 9.9 s against 3.2 s; album 3 matches its release
    assert [(x["id"], x["titles_differ"], x["lengths_differ"]) for x in r["suspects"]] == [(1, 1, 1)]
    assert r["progress"]["checked"] == 2 and sorted(calls) == sorted([REL, UNKNOWN])
    # a second check asks MusicBrainz for nothing; `again` asks for both
    calls.clear()
    client.post("/api/v1/library/check", json={}, headers=ME)
    assert w.run_once() == "done" and calls == []
    client.post("/api/v1/library/check", json={"again": True}, headers=ME)
    assert w.run_once() == "done" and len(calls) == 2
    assert 'id="suspects"' in client.get("/library", headers=ME).text
    assert os.path.exists(suspects.state_path(s))
    # albums judged by older rules are checked again, without `again`
    state = suspects.load(s)
    state["1"]["rules"] = suspects.RULES - 1
    suspects.save(s, state)
    calls.clear()
    client.post("/api/v1/library/check", json={}, headers=ME)
    assert w.run_once() == "done" and calls == [REL]


@needs_tools
def test_a_split_pair_moves_one_album_out_and_goes_to_doubles(tmp_path):
    from yamlo import doubles, split_pair

    s = settings_for(tmp_path)
    w = Worker(s, name="w")
    b, folder, first = imported_album(tmp_path, s)
    # a second copy of the album, its files then put into the first one's folder
    src = tmp_path / "music" / "B" / "Album"
    fixtures._tracks(src, "flac", fixtures.FLAC)
    assert b.import_folders([str(src)], overlay="move", as_is=True, sets={"wave": "test"}).returncode == 0
    lib = doubles.open_library(s)
    second = max(a.id for a in lib.albums())
    with lib.transaction():
        for n, a in ((first, "r1"), (second, "r2")):
            al = lib.get_album(n)
            al.mb_albumid = a
            al.store()
        for i in lib.get_album(second).items():
            dst = os.path.join(folder, "x " + os.path.basename(os.fsdecode(i.path)))
            os.rename(os.fsdecode(i.path), dst)
            i.path = os.fsencode(dst)
            i.store()
    before = {os.path.basename(p): audio_hash(p) for p in sorted(os.path.join(folder, f) for f in os.listdir(folder))
              if p.endswith(".flac")}  # fmt: skip
    client = TestClient(create_app(s))
    rep = client.get("/api/v1/split-albums").json()
    assert [sorted(a["id"] for a in f["albums"]) for f in rep["folders"]] == [[first, second]]
    body = {"folder": folder, "albums": [first, second], "double": True}
    # a hard-linked file: refused, nothing moved
    some = next(os.path.join(folder, f) for f in os.listdir(folder) if f.startswith("x "))
    os.link(some, tmp_path / "seeding.flac")
    r = client.post("/api/v1/split-albums/pair?dry_run=true", json=body, headers=ME)
    assert (r.status_code, r.json()["rule"]) == (409, "hard-linked")
    os.remove(tmp_path / "seeding.flac")
    p = client.post("/api/v1/split-albums/pair?dry_run=true", json=body, headers=ME).json()
    assert p["move"] == second and p["name"] == f"{os.path.basename(folder)} [album {second}]" and len(p["files"]) == 3
    assert client.post("/api/v1/split-albums/pair?dry_run=true", json={**body, "name": "a/b"},
                       headers=ME).json()["rule"] == "bad-name"  # fmt: skip
    tid = client.post("/api/v1/split-albums/pair", json={**body, "name": "Album [CD2]"}, headers=ME).json()["task"]
    r = client.post(f"/api/v1/library/albums/{second}/rematch", json={"release": REL}, headers=ME)
    assert r.json()["rule"] == "task-open"
    assert w.run_once() == "done", tasks.get(w.conn, tid)["note"]
    target = os.path.join(os.path.dirname(folder), "Album [CD2]")
    moved = sorted(os.listdir(target))
    assert len(moved) == 3 and all(f.startswith("x ") for f in moved)
    assert not any(f.startswith("x ") for f in os.listdir(folder))
    after = {f: audio_hash(os.path.join(target, f)) for f in moved}
    assert after == {f: before[f] for f in moved}  # renamed, not rewritten
    conn = library.connect_ro(b.library_db)
    assert library.album(conn, second, b.library_dir)["folder"] == target
    conn.close()
    log = os.path.join(s.work_dir, "splits", "moves.tsv")
    assert len(open(log).read().splitlines()) == 3
    assert client.get("/api/v1/split-albums").json()["folders"] == []
    # on Doubles: the same audio, so the copy that moved out may go
    row = w.conn.execute("SELECT * FROM doubles WHERE source = 'split'").fetchone()
    assert row["mbid"] == f"split:{first}+{second}" and row["state"] == "ready" and row["keep"] == f"album:{first}"
    q = doubles.plan_quarantine(w.conn, s, str(row["id"]))
    assert [m["from"] for m in q["moves"]] == [target] and q["checks"] == []
    # a navidrome scan was asked for (when configured); the task records the move
    assert split_pair.KIND == tasks.get(w.conn, tid)["kind"]
