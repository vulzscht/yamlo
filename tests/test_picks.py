"""Picks: the import of what was picked on review cards, its check after
(rule 14), undo and reimport, disc folders gathered and mapped onto media,
a Bandcamp page, a Discogs pick without a token."""

import csv
import json
import os
import subprocess
from types import SimpleNamespace

from test_beets import OFFLINE
from test_pipeline import needs_tools, settings_for

from yamlo import fixtures, net, picks, review
from yamlo import library_files as lf
from yamlo.pipeline import lock_holder
from yamlo.worker import Worker

OPTS = {"plugins": OFFLINE, "sets": {"wave": "test"}}


def card(conn, folder, kind, value, at="2000-01-01T00:00:00+00:00"):
    aid = review.ensure_album(conn, str(folder), artist_folder="A")
    conn.execute("INSERT OR REPLACE INTO picks (album_id, kind, value, who, at) VALUES (?, ?, ?, 'alice', ?)",
                 (aid, kind, value, at))  # fmt: skip
    review.refresh(conn, aid)
    return aid


def results(conn, aid):
    return [dict(r) for r in conn.execute("SELECT * FROM results WHERE album_id = ? ORDER BY id", (aid,))]


def status(conn, aid):
    return conn.execute("SELECT status FROM albums WHERE id = ?", (aid,)).fetchone()["status"]


def audio_under(root):
    return sorted(os.path.relpath(os.path.join(dp, f), root) for dp, _, fs in os.walk(root) for f in fs
                  if f.endswith(".flac"))  # fmt: skip


# --- no tools needed ---------------------------------------------------------------------


def test_a_discogs_pick_without_a_token_fails_that_card_only(tmp_path):
    s = settings_for(tmp_path)
    w = Worker(s, name="w")
    here = tmp_path / "inbox" / "A" / "Here"
    here.mkdir(parents=True)
    (here / "01 One.flac").write_bytes(b"not really flac")
    a = card(w.conn, here, "discogs", "123")
    b = card(w.conn, tmp_path / "inbox" / "A" / "Gone", "release", "r1")
    c = card(w.conn, tmp_path / "inbox" / "A" / "Skipped", "skip", "")
    assert status(w.conn, b) == "picked" and status(w.conn, c) == "skipped"
    tid = picks.queue(w.conn, who="alice", **OPTS)
    assert w.run_once() == "done"
    ra, rb = results(w.conn, a), results(w.conn, b)
    assert ra[-1]["status"] == "failed" and "needs a token" in ra[-1]["detail"] and ra[-1]["task_id"] == tid
    assert status(w.conn, a) == "failed"
    # the folder that is gone: its own result, the task went on
    assert rb[-1]["status"] == "gone" and status(w.conn, b) == "gone"
    assert results(w.conn, c) == []  # a skip is never imported
    assert rb[-1]["at"].endswith("+00:00")
    assert (here / "01 One.flac").exists()
    assert lock_holder(str(tmp_path / "work")) == ""


def test_a_card_given_by_id_that_is_imported_already_is_left_alone(tmp_path):
    w = Worker(settings_for(tmp_path), name="w")
    aid = card(w.conn, tmp_path / "inbox" / "A" / "Done", "release", "r1")
    picks.record(w.conn, aid, None, "imported", "r1", 3, "3 verified")
    picks.queue(w.conn, [aid, "nope"], **OPTS)
    assert w.run_once() == "done"
    res = json.loads(w.conn.execute("SELECT result FROM task_steps").fetchone()["result"])
    assert res["cards"] == 0 and res["skipped"] == {aid: "imported already: undo it first", "nope": "no such card"}


def test_bandcamp_page_data(tmp_path):
    one = {"track_num": 1, "title": 'One & "Only"', "duration": 4.01, "artist": "Guest"}
    data = {"artist": "Some Band", "current": {"title": "Tones", "release_date": "05 Mar 2019 00:00:00 GMT"},
            "trackinfo": [{"track_num": 2, "title": "Two", "duration": 5.52}, one]}  # fmt: skip
    attr = json.dumps(data).replace("&", "&amp;").replace('"', "&quot;")
    page = f'<html><head></head><body><script data-tralbum="{attr}" src="x.js"></script></body></html>'
    info = picks.bandcamp_info(page, "https://someband.bandcamp.com/album/tones")
    assert info["artist"] == "Some Band" and info["album"] == "Tones" and info["date"] == "2019-03-05"
    assert [t["title"] for t in info["tracks"]] == ['One & "Only"', "Two"]
    assert info["tracks"][0] == {"title": 'One & "Only"', "artist": "Guest", "seconds": 4.01}
    assert info["media"] == "Digital Media" and info["comment"].endswith("/album/tones")
    # an older page: the same data as a JavaScript object
    old = """<script>
    var TralbumData = {
        // the album
        url: "https://someband.bandcamp.com" + "/album/tones",
        artist: "Some Band",
        current: {title: "Tones", release_date: "05 Mar 2019 00:00:00 GMT"},
        trackinfo: [{track_num: 1, title: "One", duration: 4.0}, {track_num: 2, title: "Two", duration: 5.5},],
    };
    </script>"""
    info = picks.bandcamp_info(old, "u")
    assert [t["title"] for t in info["tracks"]] == ["One", "Two"] and info["date"] == "2019-03-05"
    try:
        picks.bandcamp_info("<html>nothing</html>", "u")
    except ValueError as e:
        assert "no album data" in str(e)
    else:
        raise AssertionError("a page without album data was read")


def test_discogs_release_to_details():
    d = {"title": "T", "artists": [{"name": "Band (2)", "join": "&"}, {"name": "Other", "anv": "O."}],
         "released": "1999-04-00", "labels": [{"name": "Lbl", "catno": "L-1"}], "country": "UK",
         "formats": [{"name": "CD"}], "tracklist": [{"type_": "heading", "title": "Side"},
                                                   {"type_": "track", "title": "One", "duration": "4:05"}]}  # fmt: skip
    info = picks.discogs_info(d, "77")
    assert info["artist"] == "Band & O." and info["country"] == "GB" and info["catno"] == "L-1"
    assert info["tracks"] == [{"title": "One", "artist": None, "seconds": 245}]
    assert info["comment"].endswith("/release/77")
    # the album's own year: its master release's, else the only release's
    assert info["original_date"] == "1999-04-00"
    assert picks.discogs_info({**d, "master_year": 1971}, "77")["original_date"] == "1971"
    assert picks.discogs_info({**d, "master_year": 0}, "77")["original_date"] == "1999-04-00"


def test_a_discogs_release_comes_with_the_year_of_its_master():
    asked = []

    class Net:
        def get_json(self, url, headers=None):
            asked.append(url.split(".com/")[1])
            assert headers == {"Authorization": "Discogs token=t"}
            return {"releases/7": {"id": 7, "master_id": 3}, "masters/3": {"id": 3, "year": 1971},
                    "releases/8": {"id": 8}, "releases/9": {"id": 9, "master_id": 4}}.get(asked[-1], {})  # fmt: skip

    assert net.discogs_release(Net(), "7", "t")["master_year"] == 1971
    assert net.discogs_release(Net(), "8", "t") == {"id": 8}
    assert net.discogs_release(Net(), "9", "t")["master_year"] is None  # a master that is gone
    assert net.discogs_release(Net(), "10", "t") == {}
    assert asked == ["releases/7", "masters/3", "releases/8", "releases/9", "masters/4", "releases/10"]


def test_the_albums_own_date_from_the_details_the_files_or_the_release():
    old, none = (1973, 7, None), (None, None, None)
    both = {"original_date": "1971", "date": "2011-03-14"}
    assert picks.original_ymd(both, [old, old]) == (1971, None, None)
    assert picks.original_ymd({"date": "2011-03-14"}, [old, old]) == old
    assert picks.original_ymd({"date": "2011-03-14"}, [old, none]) == (2011, 3, 14)  # not on every file
    assert picks.original_ymd({"date": "2011-03-14"}, [none, none]) == (2011, 3, 14)
    assert picks.original_ymd({}, [none]) == none


def test_a_file_is_traced_back_through_gathers_and_parking():
    chain = [("/in/A/X/CD2", "/in/A/X (CD2)"), ("/in/A/X/CD1", "/in/A/X (CD1)")]
    p = picks.ungather("/in/A/X/CD2/01.flac", chain)
    assert p == "/in/A/X (CD2)/01.flac"
    parked = [["t", "album", "/music/A/X (CD2)", "/in/A/X (CD2)"]]
    assert picks.original(p, parked) == "/music/A/X (CD2)/01.flac"
    assert picks.original("/in/A/Y/01.flac", parked) == "/in/A/Y/01.flac"


# --- with the tools (the image has them) -----------------------------------------------------------


def manual(tracks=fixtures.TRACKS):
    return json.dumps({"artist": "Tone Maker", "album": "Sines", "date": "2001-02-03", "label": "Test Label",
                       "media": "CD", "tracks": [{"title": n, "seconds": s} for n, s, _ in tracks]})  # fmt: skip


@needs_tools
def test_a_manual_pick_imported_undone_and_imported_again(tmp_path):
    s = settings_for(tmp_path)
    w = Worker(s, name="w")
    music, inbox, work = tmp_path / "music", tmp_path / "inbox", tmp_path / "work"
    src = music / "A" / "Album"
    fixtures._tracks(src, "flac", fixtures.FLAC)
    (src / "rip.log").write_text("log")
    (src / "Scans").mkdir()
    (src / "Scans" / "back.jpg").write_bytes(b"\xff\xd8\xff\xe0 not really a jpeg")
    # as the artist loop leaves it: hashed, then parked in the inbox
    lf.manifest(list(lf.walk([str(src)])), str(work / "A" / "beets" / "manifest.tsv"))
    lf.park([str(src)], str(music / "A"), str(music), str(inbox), str(work / "A" / "parked.tsv"))
    folder = inbox / "A" / "Album"
    before = sorted(os.listdir(folder))
    aid = card(w.conn, folder, "manual", manual())
    picks.queue(w.conn, who="alice", **OPTS)
    assert w.run_once() == "done"
    r = results(w.conn, aid)[-1]
    assert (r["status"], r["files"]) == ("imported", 3), r
    assert status(w.conn, aid) == "imported"
    assert audio_under(folder) == []
    lib = tmp_path / "library" / "Tone Maker"
    assert len(audio_under(lib)) == 3
    album = os.path.dirname(os.path.join(lib, audio_under(lib)[0]))
    assert os.path.basename(album) == "2001 - Sines"
    assert os.path.exists(os.path.join(album, "rip", "rip.log"))
    assert os.path.exists(os.path.join(album, "artwork", "Scans", "back.jpg"))
    # take it back: tracks and extras into the inbox folder, nothing left behind
    out = picks.undo(w.conn, s, aid, who="alice")
    assert out["tracks"] == 3 and out["extras"] == 2 and "beet remove" in out["beet_remove"]
    assert sorted(os.listdir(folder)) == before
    assert not os.path.exists(album)
    assert [x["status"] for x in results(w.conn, aid)] == ["imported", "undone"]
    assert status(w.conn, aid) == "waiting"
    # beets still lists the album: the reimport waits for the person's beet remove
    again = picks.reimport(w.conn, s, aid, who="alice", **OPTS)
    assert "task" not in again and again["waiting_for"] == out["beet_remove"]
    rm = subprocess.run(out["beet_remove"], shell=True, capture_output=True, text=True)
    assert rm.returncode == 0, rm.stderr
    again = picks.reimport(w.conn, s, aid, who="alice", **OPTS)
    assert again.get("task") and "undo" not in again
    assert w.run_once() == "done"
    # beets saw this folder before; -I keeps its history from skipping it
    assert [x["status"] for x in results(w.conn, aid)] == ["imported", "undone", "imported"]
    assert status(w.conn, aid) == "imported" and audio_under(folder) == []
    assert len(audio_under(lib)) == 3
    assert all(x["at"].endswith("+00:00") for x in results(w.conn, aid))
    assert lock_holder(str(work)) == ""


@needs_tools
def test_undo_and_reimport_run_as_tasks_in_the_worker(tmp_path):
    s = settings_for(tmp_path)
    w = Worker(s, name="w")
    music, inbox, work = tmp_path / "music", tmp_path / "inbox", tmp_path / "work"
    src = music / "A" / "Album"
    fixtures._tracks(src, "flac", fixtures.FLAC)
    lf.manifest(list(lf.walk([str(src)])), str(work / "A" / "beets" / "manifest.tsv"))
    lf.park([str(src)], str(music / "A"), str(music), str(inbox), str(work / "A" / "parked.tsv"))
    folder = inbox / "A" / "Album"
    aid = card(w.conn, folder, "manual", manual())
    picks.queue(w.conn, who="alice", **OPTS)
    assert w.run_once() == "done" and status(w.conn, aid) == "imported"
    tid = picks.queue_card(w.conn, "undo", aid, who="alice", plugins=OFFLINE)
    assert w.run_once() == "done"
    res = json.loads(w.conn.execute("SELECT result FROM task_steps WHERE task_id = ?", (tid,)).fetchone()["result"])
    assert res["tracks"] == 3 and "beet remove" in res["beet_remove"] and "moves" not in res
    undo_res = res
    ev = w.conn.execute("SELECT who, detail FROM events WHERE kind = 'pick undone' AND task_id = ?", (tid,)).fetchone()
    assert ev["who"] == "alice" and json.loads(ev["detail"])["beet_remove"] == res["beet_remove"]
    assert len(audio_under(folder)) == 3 and status(w.conn, aid) == "waiting"
    assert lock_holder(str(work)) == ""
    # the undo planned the removal of the album's rows from beets: a delete
    # waiting for a person on the Deletes page
    from yamlo import deletes

    planned = deletes.get(w.conn, undo_res["delete"])
    assert planned["kind"] == "library-remove" and planned["state"] == "planned"
    assert len(json.loads(planned["plan"])["rows"]) == 1
    # beets still lists the album: the reimport task says what a person runs first
    tid = picks.queue_card(w.conn, "reimport", aid, who="alice", plugins=OFFLINE)
    assert w.run_once() == "done"
    res = json.loads(w.conn.execute("SELECT result FROM task_steps WHERE task_id = ?", (tid,)).fetchone()["result"])
    assert res["waiting_for"].startswith("BEETSDIR=") and "task" not in res
    # the person runs the planned delete instead of typing the command
    deletes.queue_run(w.conn, planned["id"], "alice")
    assert w.run_once() == "done"
    ran = deletes.get(w.conn, planned["id"])
    assert (ran["state"], ran["ran_by"]) == ("ran", "alice"), dict(ran)
    tid = picks.queue_card(w.conn, "reimport", aid, who="alice", plugins=OFFLINE, sets={"wave": "test"})
    assert w.run_once() == "done"
    res = json.loads(w.conn.execute("SELECT result FROM task_steps WHERE task_id = ?", (tid,)).fetchone()["result"])
    assert res["task"] and w.run_once() == "done"  # the import-picks task it queued
    assert status(w.conn, aid) == "imported" and lock_holder(str(work)) == ""


@needs_tools
def test_disc_folders_picked_as_one_release_are_gathered_and_mapped(tmp_path, monkeypatch):
    s = settings_for(tmp_path)
    w = Worker(s, name="w")
    inbox, work = tmp_path / "inbox", tmp_path / "work"
    cd1, cd2 = inbox / "A" / "Box (CD1)", inbox / "A" / "Box (CD2)"
    fixtures._tracks(cd1, "flac", fixtures.FLAC, fixtures.TRACKS[:2])
    fixtures._tracks(cd2, "flac", fixtures.FLAC, fixtures.TRACKS[2:])
    lf.manifest(list(lf.walk([str(cd1), str(cd2)])), str(work / "A" / "beets" / "manifest.tsv"))

    def tr(n, title, secs):
        return {"id": f"t{n}", "position": n, "title": title, "length": int(secs * 1000),
                "recording": {"id": f"rec-{title}"}}  # fmt: skip

    # the vinyl repeats CD1's songs at near-equal lengths: CD1 must still land on medium 1
    vinyl = {"position": 3, "format": '12" Vinyl', "tracks": [tr(1, "One", 4.3), tr(2, "Two", 5.6)]}
    release = {"id": "rel-1", "title": "Box", "date": "1990-05", "artist-credit": [{"name": "Tone Maker"}],
               "release-group": {"id": "rg-1", "first-release-date": "1977-10", "primary-type": "Album",
                                 "secondary-types": ["Live"]},
               "media": [{"position": 1, "format": "CD", "tracks": [tr(1, "One", 4.0), tr(2, "Two", 5.5)]},
                         {"position": 2, "format": "CD", "tracks": [tr(1, "Three", 3.2)]}, vinyl]}  # fmt: skip
    monkeypatch.setattr(picks, "mb_release", lambda client, mbid: release)
    a, b = card(w.conn, cd1, "release", "rel-1"), card(w.conn, cd2, "release", "rel-1")
    picks.queue(w.conn, **OPTS)
    assert w.run_once() == "done"
    ra, rb = results(w.conn, a)[-1], results(w.conn, b)[-1]
    assert ra["status"] == "imported", ra
    assert (rb["status"], rb["files"], rb["detail"]) == (ra["status"], 3, ra["detail"])
    assert "2 disc folders as one album" in ra["detail"] and "CD1 -> 1, CD2 -> 2" in ra["detail"]
    with open(work / "A" / "gathered.tsv", encoding="utf-8") as fh:
        rows = [r for r in csv.reader(fh, delimiter="\t")]
    assert [(r[1], os.path.basename(r[2]), os.path.basename(r[3])) for r in rows] == [
        ("gather", "CD1", "Box (CD1)"), ("gather", "CD2", "Box (CD2)")]  # fmt: skip
    from mediafile import MediaFile

    lib = tmp_path / "library"
    discs = sorted((MediaFile(os.path.join(lib, p)).disc, MediaFile(os.path.join(lib, p)).title)
                   for p in audio_under(lib))  # fmt: skip
    assert discs == [(1, "One"), (1, "Two"), (2, "Three")]
    m = MediaFile(os.path.join(lib, audio_under(lib)[0]))
    assert m.mb_albumid == "rel-1"
    # the folder is named by the album's first year, not the edition's; its types as beets writes them
    assert {os.path.dirname(p) for p in audio_under(lib)} == {os.path.join("Tone Maker", "1977 - Box")}
    assert (m.year, m.original_year, m.original_month, m.albumtype, m.albumtypes) == (
        1990, 1977, 10, "album", ["album", "live"])  # fmt: skip


def test_a_cover_is_fetched_for_an_as_is_import_and_its_absence_is_said(tmp_path):
    folder, album = str(tmp_path / "in"), str(tmp_path / "lib" / "Box")
    art = tmp_path / "cover.jpg"
    pl = picks.Place("A", str(tmp_path / "A"))
    os.makedirs(pl.bdir)
    picks.append_tsv(pl.moves, [["t", "item_moved", f"{folder}/{n}.flac", f"{album}/{n}.flac"] for n in (1, 2)])
    calls = []

    def run(args, logs=None, timeout=0):
        calls.append(args)
        out = "7\n7\n" if args[:3] == ["ls", "-f", "$album_id"] else str(art) if "-a" in args else ""
        return SimpleNamespace(stdout=out, stderr="", returncode=0)

    beets = SimpleNamespace(plugins=None, run=run)
    ctx = SimpleNamespace(beets=beets)
    assert picks.fetch_cover(ctx, pl, folder, 0) == "no cover found (see Covers)"
    assert ["fetchart", "-q", "id:7"] in calls
    art.write_bytes(b"jpg")
    assert picks.fetch_cover(ctx, pl, folder, 0) == ""
    # nothing moved by this import, or no fetchart: nothing asked
    calls.clear()
    assert picks.fetch_cover(ctx, pl, folder, 2) == ""
    beets.plugins = OFFLINE
    assert picks.fetch_cover(ctx, pl, folder, 0) == "" and calls == []


@needs_tools
def test_a_file_left_in_the_folder_is_a_problem(tmp_path):
    work = tmp_path / "work"
    folder = tmp_path / "inbox" / "A" / "Album"
    files = fixtures._tracks(folder, "flac", fixtures.FLAC, fixtures.TRACKS[:2])
    pl = picks.Place("A", str(work / "A"))
    lf.manifest([str(f) for f in files], pl.manifest)
    before = {str(folder): 2}
    # beets took the first track and left the second (a shorter edition)
    dest = tmp_path / "library" / "A" / "Album"
    dest.mkdir(parents=True)
    os.rename(files[0], dest / files[0].name)
    with open(pl.moves, "w", encoding="utf-8", newline="") as fh:
        csv.writer(fh, delimiter="\t").writerow(["t", "item_moved", str(files[0]), str(dest / files[0].name), "1", ""])
    st, n, detail = picks.after_import(pl, str(folder), 0, 0, 0, before)
    assert (st, n) == ("problems", 1), detail
    assert "1 moved out" in detail and "1 files left behind" in detail
    # the same with nothing left: imported
    os.rename(files[1], dest / files[1].name)
    with open(pl.moves, "a", encoding="utf-8", newline="") as fh:
        csv.writer(fh, delimiter="\t").writerow(["t", "item_moved", str(files[1]), str(dest / files[1].name), "2", ""])
    assert picks.after_import(pl, str(folder), 0, 0, 0, before) == ("imported", 2, "2 verified")
    # beets moved nothing: not taken
    assert picks.after_import(pl, str(folder), 0, 2, 0, before)[0] == "not-taken"
    assert picks.after_import(pl, str(folder), 1, 2, 0, before)[0] == "failed"


@needs_tools
def test_undo_puts_the_cover_back_where_the_next_import_takes_it(tmp_path):
    s = settings_for(tmp_path)
    w = Worker(s, name="w")
    music, inbox, work = tmp_path / "music", tmp_path / "inbox", tmp_path / "work"
    src = music / "A" / "Album"
    fixtures._tracks(src, "flac", fixtures.FLAC)
    lf.manifest(list(lf.walk([str(src)])), str(work / "A" / "beets" / "manifest.tsv"))
    lf.park([str(src)], str(music / "A"), str(music), str(inbox), str(work / "A" / "parked.tsv"))
    folder = inbox / "A" / "Album"
    aid = card(w.conn, folder, "manual", manual())
    picks.queue(w.conn, who="alice", **OPTS)
    assert w.run_once() == "done"
    lib = tmp_path / "library" / "Tone Maker"
    album = os.path.dirname(os.path.join(lib, audio_under(lib)[0]))
    # the tagger's cover search left a cover.jpg in the album folder
    open(os.path.join(album, "cover.jpg"), "wb").write(b"\xff\xd8\xff\xe0 the cover")
    picks.undo(w.conn, s, aid, who="alice")
    assert (folder / "cover.jpg").read_bytes() == b"\xff\xd8\xff\xe0 the cover"
    assert not (folder / "Covers").exists()


def test_a_cover_named_image_of_the_rip_stays_the_cover(tmp_path):
    # the decision alone: a folder with its own front scan keeps it
    names = ["Band - Album [Front].jpg", "01.flac"]
    assert any(picks.ext_of(n) in picks.IMAGE_EXTS and any(w in n.lower() for w in picks.COVER_WORDS) for n in names)
    assert not any(picks.ext_of(n) in picks.IMAGE_EXTS and any(w in n.lower() for w in picks.COVER_WORDS)
                   for n in ["Back.jpg", "01.flac", "cover.txt"])  # fmt: skip
