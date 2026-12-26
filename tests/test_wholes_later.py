"""An album kept as whole discs on the pages of the library."""

import json
import os

import pytest
from fastapi.testclient import TestClient
from test_pipeline import settings_for
from test_wholes import ONE, TWO, do, filed, medium, needs_tools, release  # noqa: F401  (a fixture)

from yamlo import audit, bring, covers, doubles, rematch, spares, suspects, tasks
from yamlo.rebuild import save as rebuild_save
from yamlo.web import create_app
from yamlo.wholes import later, store

ME = {"x-authentik-username": "alice"}
pytestmark = needs_tools


@pytest.fixture
def s(tmp_path):
    """As in test_wholes, with beets' database."""
    down = tmp_path / "music" / "downloads"
    down.mkdir(parents=True)
    (tmp_path / "beets").mkdir()
    return settings_for(tmp_path, downloads_dir=down, beets_library=tmp_path / "beets" / "library.db")


@pytest.fixture
def w(s, filed):  # noqa: F811
    """The album, beside beets' (empty) library."""
    from beets.library import Library

    c, aid, rel = filed
    lib = Library(str(s.beets_library), str(s.library_dir))
    return s, c, aid, rel, lib, TestClient(create_app(s), headers=ME)


def in_beets(s, lib, rid, titles, fmt="MP3"):
    from beets.library import Item

    folder = s.library_dir / "The Band" / "Lossy"
    folder.mkdir(parents=True)
    items = []
    for n, t in enumerate(titles, 1):
        p = folder / f"{n}.mp3"
        p.write_bytes(b"\xff\xfb\x90\x00" + bytes(400) + bytes([n]))
        items.append(Item(path=os.fsencode(p), title=t, track=n, tracktotal=len(titles), disc=1, album="Real Title",
                          albumartist="The Band", artist="The Band", mb_albumid=rid, format=fmt, bitrate=128000,
                          length=3.0))  # fmt: skip
    a = lib.add_album(items)
    a.mb_albumid = rid
    a.store()
    return a.id, folder


def test_the_library_page_finds_and_shows_it(w):
    s, c, aid, rel, _, web = w
    for q in ("", "real title", "Dos", str(aid)):
        rows = web.get("/api/v1/library/albums", params={"query": q}).json()
        assert [(r["id"], r["whole"], r["tracks"], r["discs"]) for r in rows] == [(aid, True, 6, 2)], q
    a = web.get(f"/api/v1/library/albums/{aid}").json()
    assert [round(i["start"]) for i in a["items"][:3]] == [0, 3, 6] and a["mb_albumid"] == ONE
    assert web.get("/api/v1/library/albums/-99").status_code == 404
    lib = web.get("/api/v1/status").json()["library"]
    assert (lib["albums"], lib["items"]) == (1, 6)
    r = web.post(f"/api/v1/library/albums/{aid}/albumartist", json={"value": "X"})
    assert r.status_code == 422


def test_a_re_match_from_its_page(w, monkeypatch):
    s, c, aid, rel, _, web = w
    good = {**rel, "id": TWO, "title": "Other"}
    bad = release(TWO, [medium(1, "ab", (3, 3))])
    now = {"r": bad}
    monkeypatch.setattr(rematch, "fetch_release", lambda settings, rid: now["r"])
    url = f"/api/v1/library/albums/{aid}/rematch"
    assert web.post(url, params={"dry_run": True}, json={"release": TWO}).json()["refused"]
    now["r"] = good
    d = web.post(url, params={"dry_run": True}, json={"release": TWO}).json()
    assert not d["refused"] and d["titles_differ"] == 0 and d["count"] == {"album": 6, "release": 6}
    t = web.post(url, json={"release": TWO}).json()["task"]
    assert web.post(url, json={"release": TWO}).status_code == 409  # one is open
    assert c.execute("SELECT kind FROM tasks WHERE id = ?", (t,)).fetchone()["kind"] == later.REMATCH
    state, note = do(s, c, t)
    assert state == "done", note
    assert store.get(c, aid)["album"] == "Other" and store.get(c, aid)["release_id"] == TWO


def test_discogs_tracks_are_laid_over_the_discs(w):
    _, c, aid, _, _, _ = w
    a = store.get(c, aid)
    tracks = [{"title": x} for x in "abcdef"]
    got = later.shaped(a, {"id": "discogs:5", "info": {"artist": "B", "album": "A", "tracks": tracks}})
    assert [len(m["tracks"]) for m in got["media"]] == [3, 3] and later.refusal(c, a, got) == ""
    got = later.shaped(a, {"id": "discogs:5", "info": {"artist": "B", "album": "A", "tracks": tracks[:5]}})
    assert "5 tracks" in later.refusal(c, a, got)


def test_back_to_the_inbox_makes_a_card(w):
    s, c, aid, _, _, web = w
    state, note = do(s, c, web.post(f"/api/v1/library/albums/{aid}/undo", json={}).json()["task"])
    assert state == "done", note
    card = c.execute("SELECT folder, status, facts FROM albums").fetchone()
    assert card["folder"] == str(s.inbox_dir / "Band" / "Rip") and card["status"] == "waiting"
    assert json.loads(card["facts"])["discs"] == 2
    assert web.get("/api/v1/library/albums").json() == []


def test_its_delete_is_planned_for_a_person(w):
    s, c, aid, _, _, web = w
    state, note = do(s, c, web.post(f"/api/v1/library/albums/{aid}/remove", json={}).json()["task"])
    assert state == "done", note
    d = c.execute("SELECT kind, state FROM deletes").fetchone()
    assert tuple(d) == ("whole-remove", "planned") and store.get(c, aid)


def test_its_cover_is_the_file_beside_the_discs(w):
    s, c, aid, _, _, web = w
    from PIL import Image

    folder = store.get(c, aid)["folder"]
    Image.new("RGB", (500, 500), "red").save(os.path.join(folder, "artwork-front.jpg"))
    before = {p: os.stat(p).st_mtime_ns for p in store.files(store.get(c, aid))}
    assert do(s, c, tasks.enqueue(c, covers.SCAN, {}))[0] == "done"
    row = c.execute("SELECT * FROM covers WHERE album_id = ?", (aid,)).fetchone()
    assert row["state"] == "odd" and row["path"] == folder  # the cover there is no image
    r = web.post(f"/api/v1/covers/{aid}/apply", json={"kind": "local", "path": "artwork-front.jpg"},
                 headers={"if-match": str(row["version"])})  # fmt: skip
    assert r.status_code == 200, r.text
    state, note = do(s, c, r.json()["task"])
    assert state == "done", note
    with Image.open(os.path.join(folder, "cover.jpg")) as im:
        assert im.size == (500, 500)
    assert {p: os.stat(p).st_mtime_ns for p in before} == before
    assert web.get(f"/covers?q={aid}").status_code == 200


def test_a_lossy_copy_in_beets_is_its_double(w):
    s, c, aid, _, lib, web = w
    other, folder = in_beets(s, lib, ONE, ["Uno", "Dos", "Tres", "X", "Y", "Z"])
    doubles.plan(c, s)
    row = c.execute("SELECT * FROM doubles").fetchone()
    assert (row["keep"], row["verdict"], row["state"]) == (f"album:{aid}", "upgrade", "ready")
    assert web.get("/doubles").status_code == 200
    with pytest.raises(tasks.Stopped, match="whole disc"):
        doubles.compare_rows(c, s, row["id"])
    plan = doubles.plan_quarantine(c, s, "ready")
    assert [(m["album_id"], m["kept_album"]) for m in plan["moves"]] == [(other, aid)], plan["checks"]
    doubles.run_quarantine(c, s, {"id": 1}, plan)
    assert not folder.exists() and len(doubles.plan_free(c, s, plan["moves"][0]["to"])["files"]) == 6
    assert doubles.groups(c, doubles.open_library(s)) == []


def test_the_discs_can_be_the_copy_that_goes(w):
    s, c, aid, _, lib, _ = w
    other, _ = in_beets(s, lib, ONE, ["Uno", "Dos", "Tres", "X", "Y", "Z"])
    doubles.plan(c, s)
    row = c.execute("SELECT * FROM doubles").fetchone()
    doubles.decide(c, row["id"], row["version"], [f"album:{other}"], "me")
    plan = doubles.plan_quarantine(c, s, str(row["id"]))
    assert [m["album_id"] for m in plan["moves"]] == [aid], plan["checks"]
    doubles.run_quarantine(c, s, {"id": 1}, plan)
    assert store.get(c, aid) is None and doubles.plan_free(c, s, plan["moves"][0]["to"])["files"]


def test_the_other_pages_know_it(w, monkeypatch):
    s, c, aid, rel, lib, web = w
    a = store.get(c, aid)
    # a comparison finds its tracks
    have = bring.in_library(s, "Band")
    assert [t["key"] for t in have][:3] == ["uno", "dos", "tres"] and {t["path"] for t in have} == set(store.files(a))
    # the records of the library hold its folder
    assert rebuild_save.album_folders(s, c) == {a["folder"]}
    # the audit finds its files in the library
    sh = audit.Shared(c, s)
    p = store.files(a)[0]
    assert audit.place_of(sh, "/gone", ["/gone"], {"to": p, "item": None}, set(), {})["album"] == aid
    # the check against its release
    monkeypatch.setattr(rematch, "fetch_release", lambda settings, rid: release(ONE, [medium(1, "ab", (3, 3))]))
    assert do(s, c, suspects.queue(c))[0] == "done"
    got = web.get("/api/v1/library/suspects").json()
    assert [x["id"] for x in got["suspects"]] == [aid] and got["progress"]["matched"] == 1
    # the queue names it
    t = tasks.enqueue(c, later.UNDO, {"album": aid})
    r = web.get("/api/v1/queue").json()
    assert next(x for x in r["waiting"] if x["id"] == t)["about"] == f"{a['albumartist']} – {a['album']}"


def test_the_skipped_page_and_unmark(w):
    s, c, _, _, _, web = w
    p = s.downloads_dir / "Lossy" / "a.mp3"
    p.parent.mkdir()
    p.write_bytes(b"x" * 10)
    spares.record(c, str(p), "Band", spares.MARKED, "/x/a.flac", "MP3 beside a FLAC", 10)
    spares.record(c, "/gone/b.mp3", "Band", spares.REMOVED, "/x/b.flac", "MP3 beside a FLAC", 20)
    page = web.get("/skipped").text
    assert "downloads/Lossy/a.mp3" in page and "1 file marked" in page and "/gone/b.mp3" in page
    assert "No spare copies of Other" in web.get("/skipped?artist=Other").text
    got = web.get("/api/v1/skipped").json()
    assert got["marked"] == {"files": 1, "bytes": 10} and got["removed"] == {"files": 1, "bytes": 20}
    assert web.post("/api/v1/skipped/unmark", json={"path": "/gone/b.mp3"}).status_code == 404
    state, note = do(s, c, web.post("/api/v1/skipped/unmark", json={"path": str(p)}).json()["task"])
    assert state == "done", note
    assert web.get("/api/v1/skipped").json()["marked"]["files"] == 0 and p.exists()
