"""Review cards for parked albums: which folders get one, what it says, the
identification queued after it, and a second run that finds nothing."""

import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from test_pipeline import needs_tools, settings_for

from yamlo import artist_task, cards, db, fixtures, library_files, picks, review, tasks
from yamlo.identify import task as id_task
from yamlo.pipeline import Options
from yamlo.web import create_app
from yamlo.worker import Worker, ensure_schedules

ME = {"x-authentik-username": "alice"}
T1, T2 = "2030-01-01T00:00:00+00:00", "2030-02-01T00:00:00+00:00"


@pytest.fixture
def lab(tmp_path):
    s = settings_for(tmp_path)
    return s, db.open_db(s.app_db), tmp_path


def park(tmp, artist, album, at=T1, audio=True, kind="album"):
    dst = tmp / "inbox" / artist / album
    dst.mkdir(parents=True, exist_ok=True)
    if audio:
        (dst / "01 One.flac").write_bytes(b"not really flac")
    src = str(tmp / "music" / artist / album)
    picks.append_tsv(str(tmp / "work" / artist / "parked.tsv"), [[at, kind, src, str(dst)]])
    return str(dst), src


def cards_of(conn):
    return {r["folder"]: r for r in conn.execute("SELECT * FROM albums")}


def test_each_parked_album_gets_a_card_once(lab):
    s, conn, tmp = lab
    one, _ = park(tmp, "Band A", "Box/2001 - One")
    two, _ = park(tmp, "Band B", "Two")
    park(tmp, "Band B", "Emptied", audio=False)
    park(tmp, "Band B", "x.torrent", kind="torrent")
    picks.append_tsv(str(tmp / "work" / "Band B" / "parked.tsv"), [[T1, "album", "/a", str(tmp / "elsewhere")]])
    out = cards.make(conn, s, who="alice")
    got = cards_of(conn)
    assert set(got) == {one, two} and out["cards"] == 2
    assert {got[one][k] for k in ("artist_folder", "name", "status")} == {"Band A", "2001 - One", "waiting"}
    f = json.loads(got[one]["facts"])
    assert f["files"] == 1 and f["formats"] == ["flac"] and f["file_names"] == ["01 One.flac"]
    t = tasks.get(conn, out["identify"])
    assert t["kind"] == "identify" and t["who"] == "alice"
    assert set(json.loads(t["args"])["albums"]) == {got[one]["id"], got[two]["id"]}
    assert cards.make(conn, s) == {"cards": 0, "identify": None}


def test_one_artist_only_and_no_lookups_when_told(lab):
    s, conn, tmp = lab
    one, _ = park(tmp, "Band [A]", "One")
    park(tmp, "Band B", "Two")
    assert cards.make(conn, s, "Band [A]", identify=False) == {"cards": 1, "identify": None}
    assert set(cards_of(conn)) == {one}
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0


def test_a_card_stays_as_it_is_unless_its_folder_came_back(lab):
    s, conn, tmp = lab
    for name, status in (("Waiting", None), ("Double", "double"), ("Again", "imported"), ("Gone", "gone")):
        aid = review.ensure_album(conn, park(tmp, "A", name)[0], artist_folder="A")
        if status:
            conn.execute("INSERT INTO results (album_id, status, at) VALUES (?, ?, '2030-01-15T00:00:00+00:00')",
                         (aid, status))  # fmt: skip
        review.refresh(conn, aid)
    again, _ = park(tmp, "A", "Again", at=T2)
    assert {p["folder"].rsplit("/", 1)[1] for p in cards.missing(conn, s)} == {"Again", "Gone"}
    assert cards.make(conn, s)["cards"] == 2
    got = {f.rsplit("/", 1)[1]: r["status"] for f, r in cards_of(conn).items()}
    assert got == {"Waiting": "waiting", "Double": "double", "Again": "waiting", "Gone": "waiting"}
    assert cards.make(conn, s)["cards"] == 0


def test_a_card_never_looked_up_is_asked_again(lab):
    s, conn, tmp = lab
    park(tmp, "Band A", "One")
    park(tmp, "Band A", "Two")
    first = cards.make(conn, s)["identify"]
    assert cards.make(conn, s)["identify"] is None  # that task will ask
    one, two = sorted(json.loads(tasks.get(conn, first)["args"])["albums"])
    # it ended with an answer for one of them only
    conn.execute("UPDATE tasks SET state = 'done' WHERE id = ?", (first,))
    conn.execute("UPDATE albums SET verdict = ? WHERE id = ?", (json.dumps({"kind": "album"}), one))
    assert cards.make(conn, s, "Band B") == {"cards": 0, "identify": None}
    again = cards.make(conn, s)
    assert again["cards"] == 0 and json.loads(tasks.get(conn, again["identify"])["args"]) == {"albums": [two]}
    # a card a person decided is not asked
    conn.execute("UPDATE tasks SET state = 'done' WHERE id = ?", (again["identify"],))
    conn.execute("INSERT INTO picks (album_id, kind, at) VALUES (?, 'skip', ?)", (two, T1))
    review.refresh(conn, two)
    assert cards.make(conn, s)["identify"] is None


def test_the_card_carries_what_the_rip_files_and_the_scans_say(lab):
    s, conn, tmp = lab
    folder, src = park(tmp, "Band A", "One")
    other, src2 = park(tmp, "Band A", "Two")
    (tmp / "inbox/Band A/One/a.cue").write_text(
        'PERFORMER "Band A"\nTITLE "One"\nFILE "a.wav" WAVE\n  TRACK 01 AUDIO\n    TITLE "Song"\n'
    )
    (tmp / "inbox/Band A/One/a.log").write_text("Exact Audio Copy\n\nBand A / One\n")
    picks.append_tsv(str(tmp / "work/Band A/beets/identify2.tsv"), [
        [src, 2, "r1 r2", "exact", "log a.log: disc x exact -> 3 | scan: zbar 1 on b.jpg; scan barcode matches 2 of 3"],
        [src2, 2, "r3 r4", "exact", "log a.log: disc x exact -> 2 | scan: scan barcode matches none of 2"],
    ])  # fmt: skip
    cards.make(conn, s)
    got = cards_of(conn)
    f = json.loads(got[folder]["facts"])
    assert f["name_hints"] == [{"on": "a.cue", "text": 'PERFORMER "Band A"\nTITLE "One"'},
                               {"on": "rip log a.log", "text": "Band A / One"}]  # fmt: skip
    assert f["found"] == ["r1", "r2"] and json.loads(got[other]["facts"])["found"] == []
    # the identification counts them as evidence
    card = id_task.card_of(conn, got[folder])
    assert card["candidates"] == [{"mbid": "r1", "scan_match": True}, {"mbid": "r2", "scan_match": True}]


@needs_tools
def test_the_tags_of_the_files(lab):
    s, conn, tmp = lab
    artist = fixtures.make(tmp / "music")
    album = artist / "2009 - Two Discs"  # a parked album of disc folders is one card
    log = tmp / "work" / artist.name / "parked.tsv"
    log.parent.mkdir(parents=True)
    library_files.park([str(album)], str(artist), str(tmp / "music"), str(tmp / "inbox"), str(log))
    assert cards.make(conn, s, artist.name)["cards"] == 1
    (r,) = cards_of(conn).values()
    f = json.loads(r["facts"])
    assert f["files"] == 3 and f["size_mb"] > 0 and f["tag_album"] == "2009 - Two Discs" and f["tag_artist"]
    assert [n.split("/")[0] for n in f["file_names"]] == ["CD1", "CD1", "CD2"]


def test_the_page_starts_it_for_every_artist(lab):
    s, _, tmp = lab
    w = Worker(s, name="w")
    folder, _ = park(tmp, "Band A", "One")
    client = TestClient(create_app(s))
    assert "look for albums without a card" in client.get("/review", headers=ME).text
    r = client.post("/api/v1/cards?dry_run=true", json={}, headers=ME)
    assert r.json() == {"dry_run": True, "folders": [folder]} and not cards_of(w.conn)
    r = client.post("/api/v1/cards", json={}, headers=ME)
    tid = r.json()["task"]
    assert client.post("/api/v1/cards", json={}, headers=ME).json() == {"task": tid}  # still queued: the same one
    assert w.run_once() == "done"
    assert folder in cards_of(w.conn)
    assert "One" in client.get("/review?artist=Band%20A", headers=ME).text
    assert w.conn.execute("SELECT kind FROM tasks WHERE state = 'queued'").fetchall()[0]["kind"] == "identify"
    # a card without releases says why, once no lookup is under way
    said = "MusicBrainz or Discogs did not answer"
    assert said not in client.get("/review?artist=Band%20A", headers=ME).text
    w.conn.execute("UPDATE tasks SET state = 'done'")
    assert said in client.get("/review?artist=Band%20A", headers=ME).text


def test_it_runs_on_a_schedule_where_there_is_an_inbox(lab):
    s, conn, tmp = lab
    w = Worker(s, name="w")
    ensure_schedules(conn, s)
    assert [tasks.get(conn, t)["kind"] for t in w.due()] == ["cards"]
    ensure_schedules(conn, settings_for(tmp, inbox_dir=None))
    assert conn.execute("SELECT enabled FROM schedules WHERE name = 'cards'").fetchone()[0] == 0


def test_an_import_ends_with_the_cards_of_what_it_parked(lab):
    s, conn, tmp = lab
    folder, _ = park(tmp, "Band A", "One")
    said = []
    p = SimpleNamespace(artist="Band A", opts=Options(), say=said.append, finish=lambda: "ok",
                        read_status=lambda: {"note": "n"}, parked=lambda: 1, src=str(tmp / "gone"))  # fmt: skip
    tid = tasks.enqueue(conn, "artist", {"artist": "Band A"}, who="alice")
    out = artist_task.finish(tasks.Run(conn, tasks.get(conn, tid), {"artist": "Band A"}, s, {"p": p}))
    assert out["parked"] == 1 and out["cards"] == 1 and said == ["cards: 1 albums wait on the review page"]
    assert tasks.get(conn, out["identify"])["who"] == "alice" and folder in cards_of(conn)
    p.opts = Options(plan=True)
    park(tmp, "Band A", "Two")
    artist_task.finish(tasks.Run(conn, tasks.get(conn, tid), {"artist": "Band A"}, s, {"p": p}))
    assert len(cards_of(conn)) == 1  # a plan makes none
