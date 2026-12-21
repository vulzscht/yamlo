"""Audit: every file of an artist's manifest followed through the logs (parked,
gathered in both formats, moves, an undone import, re-match moves, the
quarantine, deletes that ran, ALAC twins) to where it is now; the folders'
statuses and the findings; the task writes nothing but app.db; the pages and
the API."""

import json
import os
import shutil
import sqlite3

import pytest
from fastapi.testclient import TestClient
from test_pipeline import listing, settings_for

from yamlo import audit, db, fixtures, tasks
from yamlo.audio import audio_hash
from yamlo.web import create_app
from yamlo.worker import Worker

ART = "Artist"
needs_audio = pytest.mark.skipif(
    not all(shutil.which(t) for t in ("ffmpeg", "flac")), reason="needs ffmpeg and flac (the image has them)"
)
T0, T1, T2, T3 = "2026-01-01T10:00:00", "2026-01-02T10:00:00", "2026-01-03T10:00:00", "2026-01-04T10:00:00"


def put(path, data=b"x"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)
    return str(path)


def tsv(path, rows):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        for r in rows:
            fh.write("\t".join(map(str, r)) + "\n")


def beets(path, albums):
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE albums (id INTEGER PRIMARY KEY, album TEXT, albumartist TEXT, year INTEGER, mb_albumid TEXT)"
    )
    conn.execute(
        "CREATE TABLE items (id INTEGER PRIMARY KEY, album_id INTEGER, title TEXT, path BLOB,"
        " disc INTEGER, disctotal INTEGER, track INTEGER, tracktotal INTEGER)"
    )
    for a in albums:
        conn.execute("INSERT INTO albums VALUES (?, ?, ?, ?, ?)", (a["id"], a["album"], ART, a["year"], a["mbid"]))
        for iid, p, disc, dt, track, tt in a["items"]:
            conn.execute(
                "INSERT INTO items VALUES (?, ?, 't', ?, ?, ?, ?, ?)",
                (iid, a["id"], str(p).encode(), disc, dt, track, tt),
            )
    conn.commit()
    conn.close()
    return path


def world(tmp):
    """One artist with a file in every place."""
    s = settings_for(tmp, beets_library=tmp / "library.db")
    src, lib, inbox, work = (
        str(x) for x in (tmp / "music" / ART, tmp / "library" / ART, tmp / "inbox" / ART, tmp / "work" / ART)
    )
    st = work
    S = lambda *p: os.path.join(src, *p)  # noqa: E731
    L = lambda *p: os.path.join(lib, *p)  # noqa: E731
    In = lambda *p: os.path.join(inbox, *p)  # noqa: E731
    man = [
        S("A - First", "01.flac"),
        S("A - First", "02.flac"),
        S("B - Box", "CD1", "01.flac"),
        S("B - Box", "CD2", "01.flac"),
        S("C - Waiting", "01.flac"),
        S("D - Gone", "01.flac"),
        S("E - Twin", "01.m4a"),
        S("F - Lost", "01.flac"),
        S("G - Left", "01.flac"),
        S("H - Split", "01.flac"),
        S("Q - Quar", "01.flac"),
        S("S - Swap", "01.m4a"),
        S("K - Conv", "01.m4a"),
    ]
    tsv(
        os.path.join(st, "beets", "manifest.tsv"),
        [["path", "size", "kind", "hash"]] + [[p, 1, "flac-md5", "h"] for p in man],
    )
    moves = os.path.join(st, "beets", "moves.tsv")
    # A: the first pass; 02 re-matched into another folder later; the cover and a txt left in the source
    put(L("2000 - First", "01.flac"))
    put(L("2000 - First (Remaster)", "02.flac"))
    put(S("A - First", "cover.jpg"))
    put(S("A - First", "info.txt"))
    tsv(
        moves,
        [
            [T0, "item_moved", S("A - First", "01.flac"), L("2000 - First", "01.flac"), 1, "mb-first"],
            [T0, "item_moved", S("A - First", "02.flac"), L("2000 - First", "02.flac"), 2, "mb-first"],
        ],
    )
    tsv(
        os.path.join(tmp / "work", "rematch", "7", "moves.tsv"),
        [[T2, "item_moved", L("2000 - First", "02.flac"), L("2000 - First (Remaster)", "02.flac"), 2, "mb-first"]],
    )
    tsv(
        os.path.join(st, "beets", "check.tsv"),
        [
            ["source", "destination", "problems"],
            [S("A - First", "01.flac"), L("2000 - First", "01.flac"), "audio differs"],
            [S("A - First", "02.flac"), L("2000 - First", "02.flac"), ""],
        ],
    )
    # B: two disc folders parked, gathered (one in the artist's log, one in the earlier tool's), imported;
    # CD2 imported once before, undone, then imported again
    parked = os.path.join(st, "parked.tsv")
    for d in ("CD1", "CD2"):
        tsv(parked, [[T0, "album", S("B - Box", d), In("B - Box", d)]])
    tsv(os.path.join(st, "gathered.tsv"), [[T1, "gather", In("B - Box (all discs)", "CD1"), In("B - Box", "CD1")]])
    tsv(os.path.join(tmp / "work", "gathered.tsv"), [[T1, In("B - Box (all discs)", "CD2"), In("B - Box", "CD2")]])
    tsv(moves, [[T0, "item_moved", In("B - Box", "CD2", "01.flac"), L("2001 - Box", "old.flac"), 90, "mb-box"]])
    tsv(
        os.path.join(st, "undone.tsv"),
        [[T0 + "5", "card-b2", L("2001 - Box", "old.flac"), In("B - Box", "CD2", "01.flac")]],
    )
    put(L("2001 - Box", "01-01.flac"))
    put(L("2001 - Box", "02-01.flac"))
    tsv(
        moves,
        [
            [T2, "item_moved", In("B - Box (all discs)", "CD1", "01.flac"), L("2001 - Box", "01-01.flac"), 3, "mb-box"],
            [T2, "item_moved", In("B - Box (all discs)", "CD2", "01.flac"), L("2001 - Box", "02-01.flac"), 4, "mb-box"],
        ],
    )
    # C: waiting in the inbox, picked as a release already in the library
    tsv(parked, [[T0, "album", S("C - Waiting"), In("C - Waiting")]])
    put(In("C - Waiting", "01.flac"))
    # D: parked, then deleted by a delete that ran; E: parked, removed as an ALAC twin
    tsv(parked, [[T0, "album", S("D - Gone"), In("D - Gone")], [T0, "album", S("E - Twin"), In("E - Twin")]])
    tsv(
        os.path.join(tmp / "work", "alac-twins-inbox.tsv"),
        [[T1, "deleted", In("E - Twin", "01.m4a"), "FLAC in the same folder", ""]],
    )
    # F: nowhere. G: still in the source, with an audio file no manifest names
    put(S("G - Left", "01.flac"))
    put(S("G - Left", "02.flac"))
    # H: a cue image split into tracks, the track imported
    tsv(
        os.path.join(st, "normalise", "done.tsv"),
        [[T0, "split", S("H - Split"), "img.flac", "ok", 1, json.dumps([S("H - Split", "01.flac")])]],
    )
    put(L("2002 - Split", "01.flac"))
    tsv(moves, [[T0, "item_moved", S("H - Split", "01.flac"), L("2002 - Split", "01.flac"), 5, "mb-split"]])
    # Q: imported, then its album moved to the quarantine
    tsv(moves, [[T0, "item_moved", S("Q - Quar", "01.flac"), L("2003 - Q", "01.flac"), 6, "mb-q"]])
    quar = str(tmp / "music" / "_doubles" / ART / "2003 - Q")
    put(os.path.join(quar, "01.flac"))
    tsv(
        os.path.join(tmp / "work", "doubles", "quarantined.tsv"),
        [[T3, "album", L("2003 - Q"), quar, "mb-q", 6, 1, "", "double"]],
    )
    # S: imported as an ALAC, later swapped in the library for its FLAC twin
    tsv(moves, [[T0, "item_moved", S("S - Swap", "01.m4a"), L("2004 - Swap", "01.m4a"), 7, "mb-swap"]])
    tsv(
        os.path.join(st, "alac-twins.tsv"),
        [[T1, "swapped", L("2004 - Swap", "01.m4a"), L("2004 - Swap", "01.flac"), "MD5=x"]],
    )
    put(L("2004 - Swap", "01.flac"))
    # K: parked, then converted in the inbox under the same name with no log
    tsv(parked, [[T0, "album", S("K - Conv"), In("K - Conv")]])
    put(In("K - Conv", "01.flac"))
    # a source folder with no audio left, only artwork
    put(S("Silver", "Artwork", "a.jpg"))

    beets(
        tmp / "library.db",
        [
            {
                "id": 1,
                "album": "First",
                "year": 2000,
                "mbid": "mb-first",
                "items": [
                    (1, L("2000 - First", "01.flac"), 1, 1, 1, 2),
                    (2, L("2000 - First (Remaster)", "02.flac"), 1, 1, 2, 2),
                ],
            },
            {
                "id": 2,
                "album": "Box",
                "year": 2001,
                "mbid": "mb-box",
                "items": [
                    (3, L("2001 - Box", "01-01.flac"), 1, 3, 1, 1),
                    (4, L("2001 - Box", "02-01.flac"), 2, 3, 1, 1),
                ],
            },
            {
                "id": 4,
                "album": "Swap",
                "year": 2004,
                "mbid": "mb-swap",
                "items": [(7, L("2004 - Swap", "01.flac"), 1, 1, 1, 1)],
            },
            {
                "id": 3,
                "album": "Split",
                "year": 2002,
                "mbid": "mb-split",
                "items": [(5, L("2002 - Split", "01.flac"), 1, 1, 1, 2)],
            },
        ],
    )
    conn = db.open_db(s.app_db)
    for cid, folder, status in (
        ("card-b1", In("B - Box", "CD1"), "problems"),
        ("card-b2", In("B - Box", "CD2"), "imported"),
        ("card-c", In("C - Waiting"), "picked"),
    ):
        conn.execute(
            "INSERT INTO albums (id, folder, rel, artist_folder, name, status, updated) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (cid, folder, os.path.relpath(folder, tmp / "inbox"), ART, os.path.basename(folder), status, T0),
        )
    conn.execute(
        "INSERT INTO picks (album_id, kind, value, who, at) VALUES ('card-c', 'release', 'mb-first', 'identify', ?)",
        (T1,),
    )
    conn.execute(
        "INSERT INTO deletes (kind, target, plan, state, planned_at, ran_by, ran_at)"
        " VALUES (?, ?, ?, 'ran', ?, 'bob', ?)",
        ("doubles-free", "x", json.dumps({"files": [{"path": In("D - Gone", "01.flac"), "size": 1}]}), T1, T2),
    )
    conn.execute("INSERT INTO artists (name, status, updated) VALUES (?, 'parked', ?)", (ART, T0))
    conn.close()
    return s, S


def test_every_file_is_followed_to_where_it_is_now(tmp_path):
    s, S = world(tmp_path)
    conn = db.open_db(s.app_db)
    assert audit.artists(s) == [ART]
    r = audit.audit_artist(audit.Shared(conn, s), ART)
    place = {os.path.relpath(f["src"], tmp_path / "music" / ART): f["place"] for f in r["files"]}
    assert place == {
        "A - First/01.flac": "library",
        "A - First/02.flac": "library",
        "B - Box/CD1/01.flac": "library",
        "B - Box/CD2/01.flac": "library",
        "C - Waiting/01.flac": "review",
        "D - Gone/01.flac": "deleted",
        "E - Twin/01.m4a": "alac-twin",
        "F - Lost/01.flac": "missing",
        "G - Left/01.flac": "source",
        "H - Split/01.flac": "library",
        "Q - Quar/01.flac": "quarantine",
        "S - Swap/01.m4a": "library",
        "K - Conv/01.m4a": "review",
    }
    by = {f["src"]: f for f in r["files"]}
    assert by[S("A - First", "02.flac")]["now"].endswith("2000 - First (Remaster)/02.flac")  # the re-match
    assert by[S("B - Box", "CD2", "01.flac")]["now"].endswith("2001 - Box/02-01.flac")  # the latest import
    assert by[S("B - Box", "CD1", "01.flac")]["card"] == "card-b1"
    assert by[S("D - Gone", "01.flac")]["by"] == "bob"
    assert by[S("K - Conv", "01.m4a")]["converted"] and by[S("K - Conv", "01.m4a")]["now"].endswith("01.flac")
    assert by[S("S - Swap", "01.m4a")]["swapped"] and by[S("S - Swap", "01.m4a")]["now"].endswith("01.flac")

    folders = {d["name"]: d for d in r["folders"]}
    assert folders["A - First"]["status"] == "in the library"
    assert folders["A - First"]["leftovers"] == {"other": {"jpg": 1, "txt": 1}}
    assert folders["F - Lost"]["status"] == "MISSING 1 of 1"
    assert folders["G - Left"]["status"] == "left in the source"
    assert folders["G - Left"]["leftovers"] == {"audio": ["02.flac"]}
    assert folders["Silver"]["status"] == "leftovers only"
    assert folders["H - Split"]["split"] == 1
    assert [c["status"] for c in folders["B - Box"]["cards"]] == ["problems", "imported"]

    kinds = {}
    for f in r["findings"]:
        kinds.setdefault(f["kind"], []).append(f)
    assert set(kinds) == {"missing", "card", "incomplete", "check", "leftovers"}
    cards = {f["card"]: f["text"] for f in kinds["card"]}
    assert set(cards) == {"card-b1", "card-c"}  # card-b2 says imported and is
    assert "card says problems; all 1 files are in the library" in cards["card-b1"]
    assert "already in the library (album 1)" in cards["card-c"]
    inc = {f["album"]: f["text"] for f in kinds["incomplete"]}
    assert inc == {2: "Box (2001): 2 of 3 discs (missing 3)", 3: "Split (2002): 1 of 2 tracks"}
    assert "parked" in kinds["leftovers"][0]["text"] and kinds["leftovers"][0]["folders"] == ["A - First", "Silver"]
    assert r["summary"]["worst"] == "missing"
    assert list(r["summary"]["places"]) == [k for k in audit.WORDS if k in r["summary"]["places"]]


def test_the_task_writes_only_app_db_and_the_pages_show_it(tmp_path):
    s, _ = world(tmp_path)
    before = {p: v for p, v in listing(tmp_path).items() if not p.startswith(str(s.data_dir))}
    w = Worker(s, name="w")
    tasks.enqueue(w.conn, audit.KIND, {}, who="alice")
    assert w.run_once() == "done"
    after = {p: v for p, v in listing(tmp_path).items() if not p.startswith(str(s.data_dir))}
    assert after == before
    row = w.conn.execute("SELECT * FROM audits WHERE artist = ?", (ART,)).fetchone()
    assert json.loads(row["summary"])["places"]["missing"] == 1

    client = TestClient(create_app(s))
    page = client.get("/audit").text
    assert ART in page and "missing" in page and "2 incomplete albums" in page and "2 review cards disagree" in page
    page = client.get(f"/audit/{ART}").text
    assert "MISSING 1 of 1" in page and "card says problems" in page and "leftovers only" in page
    j = client.get(f"/api/v1/audit/{ART}").json()
    assert j["summary"]["files"] == 13 and len(j["files"]) == 13
    assert client.get("/api/v1/audit").json()["artists"][0]["worst"] == "missing"
    assert client.get("/api/v1/audit/Nobody").status_code == 404

    r = client.post("/api/v1/audit", json={"artist": ART})
    assert r.status_code == 200, r.text
    assert client.post("/api/v1/audit", json={"artist": ART}).status_code == 409
    assert client.post("/api/v1/audit", json={"artist": "Nobody"}).status_code == 404


def test_the_daily_schedule_is_there_when_configured(tmp_path):
    s, _ = world(tmp_path)
    w = Worker(s, name="w")
    from yamlo.worker import ensure_schedules

    ensure_schedules(w.conn, s)
    row = w.conn.execute("SELECT * FROM schedules WHERE name = 'audit'").fetchone()
    assert row["task_kind"] == audit.KIND and row["enabled"] == 1 and row["every_minutes"] == 24 * 60


@needs_audio
def test_a_file_renamed_in_the_library_with_no_log_is_found_by_its_audio_hash(tmp_path):
    s = settings_for(tmp_path, beets_library=tmp_path / "library.db")
    src, lib, st = tmp_path / "music" / ART / "R", tmp_path / "library" / ART / "2005 - R", tmp_path / "work" / ART
    lib.mkdir(parents=True)
    for name, freq in (("01-01.flac", 440), ("01-02.flac", 880)):
        fixtures.tone(lib / name, 1, freq, ["-c:a", "flac"])
    h1, h2 = audio_hash(str(lib / "01-01.flac")), audio_hash(str(lib / "01-02.flac"))
    tsv(
        st / "beets" / "manifest.tsv",
        [["path", "size", "kind", "hash"], [src / "a.flac", 1, *h2], [src / "b.flac", 1, *h1]],
    )
    tsv(
        st / "beets" / "moves.tsv",
        [
            [T0, "item_moved", src / "a.flac", lib / "02.flac", 1, "mb-r"],
            [T0, "item_moved", src / "b.flac", lib / "01.flac", 2, "mb-r"],
        ],
    )
    beets(
        tmp_path / "library.db",
        [
            {
                "id": 1,
                "album": "R",
                "year": 2005,
                "mbid": "mb-r",
                "items": [(8, lib / "01-01.flac", 1, 1, 1, 2), (9, lib / "01-02.flac", 1, 1, 2, 2)],
            }
        ],
    )
    r = audit.audit_artist(audit.Shared(db.open_db(s.app_db), s), ART)
    now = {os.path.basename(f["src"]): (f["place"], os.path.basename(f["now"]), f.get("renamed")) for f in r["files"]}
    assert now == {"a.flac": ("library", "01-02.flac", True), "b.flac": ("library", "01-01.flac", True)}


def test_leftovers_of_an_artist_freed_by_an_earlier_tool_say_so(tmp_path):
    s, _ = world(tmp_path)
    conn = db.open_db(s.app_db)
    conn.execute("UPDATE artists SET status = 'freed' WHERE name = ?", (ART,))
    r = audit.audit_artist(audit.Shared(conn, s), ART)
    text = next(f["text"] for f in r["findings"] if f["kind"] == "leftovers")
    assert "freed by an earlier tool" in text and "has not run" not in text


def test_a_flac_swapped_in_for_its_imported_alac_twin_is_the_flacs(tmp_path):
    s = settings_for(tmp_path, beets_library=tmp_path / "library.db")
    src, lib, st = tmp_path / "music" / ART / "T", tmp_path / "library" / ART / "2006 - T", tmp_path / "work" / ART
    tsv(
        st / "beets" / "manifest.tsv",
        [
            ["path", "size", "kind", "hash"],
            [src / "01.m4a", 1, "mdat", "m"],
            [src / "01 - x.flac", 1, "flac-md5", "abc"],
        ],
    )
    tsv(st / "beets" / "moves.tsv", [[T0, "item_moved", src / "01.m4a", lib / "01.m4a", 1, "mb-t"]])
    tsv(st / "alac-twins.tsv", [[T1, "swapped", lib / "01.m4a", lib / "01.flac", "MD5=ABC"]])
    put(lib / "01.flac")
    beets(tmp_path / "library.db", [{"id": 1, "album": "T", "year": 2006, "mbid": "mb-t",
                                     "items": [(1, lib / "01.flac", 1, 1, 1, 1)]}])  # fmt: skip
    r = audit.audit_artist(audit.Shared(db.open_db(s.app_db), s), ART)
    by = {os.path.basename(f["src"]): f for f in r["files"]}
    assert (by["01 - x.flac"]["place"], by["01 - x.flac"]["now"], by["01 - x.flac"]["item"]) == (
        "library", str(lib / "01.flac"), 1)  # fmt: skip
    assert (by["01.m4a"]["place"], by["01.m4a"]["now"], "item" in by["01.m4a"]) == (
        "alac-twin", str(lib / "01.m4a"), False)  # fmt: skip


@needs_audio
def test_a_file_the_first_pass_moved_with_no_log_is_found_where_its_folder_went(tmp_path):
    s = settings_for(tmp_path, beets_library=tmp_path / "library.db")
    src, lib, st = tmp_path / "music" / ART / "U", tmp_path / "library" / ART / "2007 - U", tmp_path / "work" / ART
    lib.mkdir(parents=True)
    for name, freq in (("01.flac", 440), ("02.flac", 880)):
        fixtures.tone(lib / name, 1, freq, ["-c:a", "flac"])
    tsv(
        st / "beets" / "manifest.tsv",
        [["path", "size", "kind", "hash"], [src / "a.flac", 1, *audio_hash(str(lib / "01.flac"))],
         [src / "b.flac", 1, *audio_hash(str(lib / "02.flac"))]],
    )  # fmt: skip
    # a's move is logged, then beets renamed it (no log); b's move is not logged at all
    tsv(st / "beets" / "moves.tsv", [[T0, "item_moved", src / "a.flac", lib / "a.flac", 99, "mb-u"]])
    items = [(1, lib / "01.flac", 1, 1, 1, 2), (2, lib / "02.flac", 1, 1, 2, 2)]
    beets(tmp_path / "library.db", [{"id": 1, "album": "U", "year": 2007, "mbid": "mb-u", "items": items}])
    r = audit.audit_artist(audit.Shared(db.open_db(s.app_db), s), ART)
    by = {os.path.basename(f["src"]): f for f in r["files"]}
    assert (by["a.flac"]["place"], by["a.flac"]["item"], by["a.flac"].get("renamed")) == ("library", 1, True)
    assert (by["b.flac"]["place"], by["b.flac"]["item"], by["b.flac"].get("unlogged")) == ("library", 2, True)


def test_copies_dropped_for_a_split_cue_image_are_replaced_in_the_inbox_and_the_library(tmp_path):
    s = settings_for(tmp_path, beets_library=tmp_path / "library.db")
    src, lib, inbox, st = (tmp_path / x / ART for x in ("music", "library", "inbox", "work"))
    S = lambda *p: str(src.joinpath(*p))  # noqa: E731
    tsv(
        st / "beets" / "manifest.tsv",
        [["path", "size", "kind", "hash"]]
        + [[S(d, n), 1, "mdat", n] for d in ("V", "W") for n in ("01 v - a.m4a", "02 v - b.m4a")]
        + [[S("V", "V.ape"), 1, "ape", "v"], [S("W", "W.ape"), 1, "ape", "w"], [S("X", "01.m4a"), 1, "mdat", "x"],
           [S("X", "02.m4a"), 1, "mdat", "y"], [S("X", "X.ape"), 1, "ape", "z"]],
    )  # fmt: skip
    for d in ("V", "W", "X"):
        tsv(st / "parked.tsv", [[T0, "album", S(d), str(inbox / d)]])
    # V: split in the inbox, the tracks waiting there; the copies and the image gone
    put(inbox / "V" / "V.cue")
    put(inbox / "V" / "01 - a.flac")
    put(inbox / "V" / "02 - b.flac")
    # W: split in the inbox, the tracks imported, the image in the album's rip/
    put(lib / "2008 - W" / "rip" / "W.cue")
    for n in ("01 a.flac", "02 b.flac"):
        put(lib / "2008 - W" / n)
        tsv(st / "beets" / "moves.tsv", [[T1, "item_moved", str(inbox / "W" / n), str(lib / "2008 - W" / n), 9, "x"]])
    # X: split, but one track short of the copies that are gone: still MISSING
    put(inbox / "X" / "X.cue")
    put(inbox / "X" / "01 - a.flac")
    beets(tmp_path / "library.db", [])
    r = audit.audit_artist(audit.Shared(db.open_db(s.app_db), s), ART)
    place = {os.path.relpath(f["src"], src): (f["place"], os.path.basename(f["now"])) for f in r["files"]}
    assert place == {
        "V/01 v - a.m4a": ("replaced", "V"),
        "V/02 v - b.m4a": ("replaced", "V"),
        "V/V.ape": ("image", "V.cue"),
        "W/01 v - a.m4a": ("replaced", "2008 - W"),
        "W/02 v - b.m4a": ("replaced", "2008 - W"),
        "W/W.ape": ("image", "W.cue"),
        "X/01.m4a": ("missing", ""),
        "X/02.m4a": ("missing", ""),
        "X/X.ape": ("image", "X.cue"),
    }
    assert {d["name"]: d["status"] for d in r["folders"]}[
        "V"
    ] == "2 replaced by a cue image's tracks, 1 a cue image, split into tracks"
