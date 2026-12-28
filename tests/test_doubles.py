"""Doubles: the plan's verdicts on real albums, refused picks as candidate
copies, a decision with If-Match, the quarantine as a delete only a person
runs, doubles-free refusing a copy whose audio is not in the kept album, and
an earlier tool's quarantined.tsv and resolve.tsv taken in."""

import csv
import json
import os
import shutil

import pytest
from fastapi.testclient import TestClient
from test_pipeline import settings_for

from yamlo import db, deletes, doubles, fixtures, picks, review, tasks, tokens
from yamlo.web import create_app
from yamlo.worker import Worker

TOOLS = all(shutil.which(t) for t in ("ffmpeg", "ffprobe", "flac"))
needs_tools = pytest.mark.skipif(not TOOLS, reason="needs ffmpeg and flac (the image has them)")
ME = {"x-authentik-username": "alice"}
JSON = {"content-type": "application/json"}
M = [f"{i:08d}-0000-4000-8000-000000000000" for i in range(10)]


def make_settings(tmp_path):
    return settings_for(tmp_path, library_dir=tmp_path / "music" / "library")


def lib_of(s):
    from beets.library import Library

    os.makedirs(s.beets_dir, exist_ok=True)
    return Library(os.path.join(s.beets_dir, "library.db"), str(s.library_dir))


def tones(folder, ext, codec, freqs=(440, 550)):
    folder.mkdir(parents=True, exist_ok=True)
    out = []
    for n, f in enumerate(freqs, 1):
        p = folder / f"{n:02d} Track.{ext}"
        fixtures.tone(p, 2.0, f, codec)
        out.append(p)
    return out


def dummies(folder, n=2, ext="flac"):
    folder.mkdir(parents=True, exist_ok=True)
    out = []
    for i in range(1, n + 1):
        p = folder / f"{i:02d} Track.{ext}"
        p.write_bytes(b"not really audio %d" % i)
        out.append(p)
    return out


def add(lib, paths, mbid, fmt="FLAC", bitrate=900000, intake=False, album="Record", disc=1):
    from beets.library import Item

    items = []
    for n, p in enumerate(paths, 1):
        it = Item(path=os.fsencode(str(p)), format=fmt, bitdepth=16 if fmt != "MP3" else 0, samplerate=44100,
                  bitrate=bitrate, mb_albumid=mbid, albumartist="Band", album=album, title=f"T{n}",
                  track=n, disc=disc)  # fmt: skip
        if intake:
            it["intake"] = "lidarr"
        items.append(it)
    return lib.add_album(items)


def rows_by_mbid(conn, source="plan"):
    return {r["mbid"]: doubles.view(r) for r in conn.execute("SELECT * FROM doubles WHERE source = ?", (source,))}


def extra(row):
    return [c for c in row["copies"] if c["verdict"] != "keep"]


# --- the plan --------------------------------------------------------------------------------


@needs_tools
def test_the_plan_keeps_the_earlier_rules(tmp_path):
    s = make_settings(tmp_path)
    conn = db.open_db(s.app_db)
    lib = lib_of(s)
    L = s.library_dir / "Band"
    # identical bytes: the copy with a %aunique suffix goes, though it is the older album
    one = tones(L / "1999 - One", "flac", fixtures.FLAC)
    shutil.copytree(L / "1999 - One", L / "1999 - One [2]")
    add(lib, sorted((L / "1999 - One [2]").iterdir()), M[1])
    add(lib, one, M[1])
    # FLAC beside its ALAC conversion: the same decoded audio, FLAC stays
    add(lib, tones(L / "2000 - Two", "flac", fixtures.FLAC), M[2])
    add(lib, tones(L / "2000 - Two [ALAC]", "m4a", fixtures.ALAC), M[2], fmt="ALAC")
    # MP3 beside a FLAC with every track: an upgrade
    add(lib, tones(L / "2001 - Three [MP3]", "mp3", fixtures.MP3), M[3], fmt="MP3", bitrate=192000)
    add(lib, tones(L / "2001 - Three", "flac", fixtures.FLAC), M[3])
    # another rip of the same quality: different
    add(lib, tones(L / "2002 - Four", "flac", fixtures.FLAC), M[4])
    add(lib, tones(L / "2002 - Four [B]", "flac", fixtures.FLAC, (660, 770)), M[4])
    # an intake copy stays, a copy beside it goes; two intake copies: hold
    add(lib, tones(L / "2003 - Five", "flac", fixtures.FLAC), M[5])
    shutil.copytree(L / "2003 - Five", L / "2003 - Five [I]")
    intake = add(lib, sorted((L / "2003 - Five [I]").iterdir()), M[5], intake=True)
    add(lib, tones(L / "2004 - Six", "flac", fixtures.FLAC), M[6], intake=True)
    shutil.copytree(L / "2004 - Six", L / "2004 - Six [I]")
    add(lib, sorted((L / "2004 - Six [I]").iterdir()), M[6], intake=True)
    # Navidrome annotations on an identical copy: hold
    add(lib, tones(L / "2005 - Seven", "flac", fixtures.FLAC), M[7])
    shutil.copytree(L / "2005 - Seven", L / "2005 - Seven [2]")
    add(lib, sorted((L / "2005 - Seven [2]").iterdir()), M[7])
    ann = tmp_path / "annotations.tsv"
    ann.write_text("path\tstarred\tplay_count\trating\nBand/2005 - Seven [2]/01 Track.flac\t1\t12\t0\n")

    counts = doubles.plan(conn, s, annotations=str(ann))
    assert counts["releases"] == 7
    rows = rows_by_mbid(conn)
    r1 = rows[M[1]]
    assert [c["verdict"] for c in extra(r1)] == ["identical"] and extra(r1)[0]["dir"].endswith("[2]")
    assert r1["state"] == "ready" and extra(r1)[0]["match"] == 2
    r2 = rows[M[2]]
    assert extra(r2)[0]["formats"] == "ALAC" and extra(r2)[0]["verdict"] == "identical"
    assert "same decoded audio" in extra(r2)[0]["note"]
    r3 = rows[M[3]]
    assert extra(r3)[0]["formats"] == "MP3" and extra(r3)[0]["verdict"] == "upgrade"
    r4 = rows[M[4]]
    assert extra(r4)[0]["verdict"] == "different" and r4["state"] == "open"
    assert "0 of 2 tracks' audio also in the kept copy" in extra(r4)[0]["note"]
    r5 = rows[M[5]]
    assert r5["keep"] == f"album:{intake.id}" and extra(r5)[0]["verdict"] == "identical"
    r6 = rows[M[6]]
    assert extra(r6)[0]["verdict"] == "hold" and "intake copy: never moved" in extra(r6)[0]["note"]
    assert r6["state"] == "hold"
    r7 = rows[M[7]]
    assert extra(r7)[0]["verdict"] == "hold" and "Navidrome annotations" in extra(r7)[0]["note"]
    # a plan again changes nothing; a decided row stays as the person left it
    assert doubles.plan(conn, s, annotations=str(ann))["rows same"] == 7
    doubles.decide(conn, r4["id"], r4["version"], "all", "alice")
    assert doubles.plan(conn, s, annotations=str(ann))["rows decided"] == 1
    assert doubles.get(conn, r4["id"])["state"] == "kept"


# --- refused picks ----------------------------------------------------------------------------


def refused_card(conn, s, mbid, album_id, fmt=("mp3", fixtures.MP3)):
    folder = s.inbox_dir / "Band" / "Record (other rip)"
    tones(folder, *fmt)
    aid = review.ensure_album(conn, str(folder), artist_folder="Band")
    conn.execute("INSERT INTO picks (album_id, kind, value, who, at) VALUES (?, 'release', ?, 'alice', ?)",
                 (aid, mbid, db.now()))  # fmt: skip
    conn.execute("INSERT INTO results (album_id, status, value, detail, at) VALUES (?, 'double', ?, ?, ?)",
                 (aid, mbid, f"already in the library: album {album_id} /somewhere", db.now()))  # fmt: skip
    review.refresh(conn, aid)
    return aid, folder


@needs_tools
def test_a_refused_pick_is_a_candidate_copy_never_retried(tmp_path):
    s = make_settings(tmp_path)
    client = TestClient(create_app(s))
    conn = db.open_db(s.app_db)
    lib = lib_of(s)
    a = add(lib, tones(s.library_dir / "Band" / "1999 - Record", "flac", fixtures.FLAC), M[1])
    aid, folder = refused_card(conn, s, M[1], a.id)
    assert conn.execute("SELECT status FROM albums WHERE id = ?", (aid,)).fetchone()["status"] == "double"

    counts = doubles.plan(conn, s)
    assert counts["refused candidates"] == 1
    row = rows_by_mbid(conn, "refused")[M[1]]
    lib_copy, cand = row["copies"]
    assert lib_copy["id"] == f"album:{a.id}" and row["keep"] == lib_copy["id"]
    assert (cand["id"], cand["source"], cand["dir"]) == (f"card:{aid}", "refused pick", str(folder))
    assert cand["formats"] == "MP3" and cand["tracks"] == 2 and cand["hashes"] == 2 and cand["match"] == 0
    assert row["state"] == "open" and row["verdict"] == "refused"
    page = client.get("/doubles?state=open", headers=ME)
    assert page.status_code == 200 and str(folder) in page.text and "refused pick" in page.text
    # the plan queues nothing: a refused pick is never retried by itself
    doubles.plan(conn, s)
    assert conn.execute("SELECT COUNT(*) FROM tasks WHERE kind = 'import-picks'").fetchone()[0] == 0
    assert picks.select(conn, [aid])[0] == []

    # keeping the candidate queues its import with the doubles guard off
    r = client.put(f"/api/v1/doubles/{row['id']}/decision", json={"keep": [cand["id"]]},
                   headers={**ME, "if-match": str(row["version"])})  # fmt: skip
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["state"] == "decided" and out["decision"]["drop"] == [lib_copy["id"]]
    t = tasks.get(conn, out["decision"]["import_task"])
    assert t["kind"] == "import-picks" and json.loads(t["args"]) == {"albums": [aid], "keep_double": True}
    assert [c["id"] for c in picks.select(conn, [aid], keep_double=True)[0]] == [aid]
    # the library's copy goes only once the kept copy is in the library
    did = deletes.plan_now(conn, s, "doubles-quarantine", str(row["id"]), "alice")
    d = deletes.view(deletes.get(conn, did))
    assert d["state"] == "nothing" and any("not in the library yet" in c for c in d["checks"])


# --- a decision -------------------------------------------------------------------------------------


def insert_row(conn, copies, state="open", mbid=M[1], keep="album:1"):
    cur = conn.execute(
        "INSERT INTO doubles (mbid, source, copies, verdict, keep, state, updated) VALUES (?, 'plan', ?, ?, ?, ?, ?)",
        (mbid, json.dumps(copies), "different", keep, state, db.now()),
    )
    return int(cur.lastrowid)


def copy(aid, d, verdict, intake=False):
    return {"id": f"album:{aid}", "album_id": aid, "dir": str(d), "tracks": 2, "formats": "FLAC", "intake": intake,
            "source": "intake" if intake else "library", "verdict": verdict, "note": "", "hash": []}  # fmt: skip


def test_the_decision_needs_if_match_and_a_write_token_may_decide(tmp_path):
    s = make_settings(tmp_path)
    client = TestClient(create_app(s))
    conn = db.open_db(s.app_db)
    rid = insert_row(conn, [copy(1, "/a", "keep"), copy(2, "/b", "different"), copy(3, "/c", "hold", intake=True)])
    url = f"/api/v1/doubles/{rid}/decision"
    body = {"keep": ["album:1", "album:3"]}
    assert client.put(url, json=body, headers=ME).json()["rule"] == "if-match-required"
    r = client.put(url, json=body, headers={**ME, "if-match": "7"})
    assert (r.status_code, r.json()["rule"], r.json()["version"]) == (409, "version-changed", 1)
    assert client.put(url, json={"keep": ["album:9"]}, headers={**ME, "if-match": "1"}).json()["rule"] == "bad-decision"
    assert client.put(url, json={"keep": ["album:1"]}, headers={**ME, "if-match": "1"}).json()["rule"] == "intake-copy"
    dry = client.put(url, params={"dry_run": True}, json=body, headers={**ME, "if-match": "1"}).json()
    assert dry["dry_run"] and dry["decision"]["drop"] == ["album:2"] and doubles.get(conn, rid)["version"] == 1
    read = tokens.create(conn, "reader", "read")
    r = client.put(url, json=body, headers={**JSON, "authorization": f"Bearer {read}", "if-match": "1"})
    assert r.json()["rule"] == "read-only-token"
    write = tokens.create(conn, "agent", "write")
    r = client.put(url, json=body, headers={**JSON, "authorization": f"Bearer {write}", "if-match": "1"})
    assert r.status_code == 200 and r.json()["state"] == "decided" and r.json()["version"] == 2
    row = doubles.get(conn, rid)
    assert row["decided_by"] == "token:agent" and json.loads(row["decision"])["keep"] == ["album:1", "album:3"]
    assert client.get("/api/v1/doubles?state=decided", headers=ME).json()[0]["id"] == rid
    r = client.put(url, json={"keep": "all"}, headers={**ME, "if-match": "2"})
    assert r.json()["state"] == "kept"
    assert client.get(f"/api/v1/doubles/{rid}", headers=ME).json()["decision"]["drop"] == []


# --- the quarantine -------------------------------------------------------------------------------


def test_the_quarantine_is_a_delete_a_token_cannot_run(tmp_path):
    s = make_settings(tmp_path)
    client = TestClient(create_app(s))
    w = Worker(s, name="w")
    lib = lib_of(s)
    L = s.library_dir / "Band"
    keep = add(lib, dummies(L / "1999 - Record"), M[1])
    extra_paths = dummies(L / "1999 - Record [2]")
    (L / "1999 - Record [2]" / "cover.jpg").write_bytes(b"jpeg")
    gone = add(lib, extra_paths, M[1])
    rid = insert_row(w.conn, [copy(keep.id, L / "1999 - Record", "keep"),
                              copy(gone.id, L / "1999 - Record [2]", "identical")],
                     state="ready", keep=f"album:{keep.id}")  # fmt: skip
    tok = tokens.create(w.conn, "agent", "write")
    agent = {**JSON, "authorization": f"Bearer {tok}"}
    # an agent may plan it (a plan moves nothing)
    r = client.post(f"/api/v1/doubles/{rid}/quarantine", json={}, headers=agent)
    assert r.status_code == 200, r.text
    assert w.run_once() == "done"
    d = w.conn.execute("SELECT * FROM deletes WHERE kind = 'doubles-quarantine'").fetchone()
    plan = json.loads(d["plan"])
    qdir = s.music_root / "_doubles" / "Band" / "1999 - Record [2]"
    assert d["state"] == "planned" and [m["to"] for m in plan["moves"]] == [str(qdir)]
    assert [x["album_id"] for x in plan["rows"]] == [gone.id] and plan["moves"][0]["why"] == "identical"
    assert (L / "1999 - Record [2]").is_dir()
    assert "move these folders" in client.get("/deletes", headers=ME).text
    # only a person runs it
    r = client.post(f"/api/v1/deletes/{d['id']}/run", json={}, headers=agent)
    assert (r.status_code, r.json()["rule"]) == (403, "delete-needs-a-person")
    r = client.post(f"/api/v1/deletes/{d['id']}/run", json={}, headers=ME)
    assert r.status_code == 200
    assert w.run_once() == "done"
    assert not (L / "1999 - Record [2]").exists() and (qdir / "cover.jpg").exists()
    assert sorted(p.name for p in qdir.iterdir()) == ["01 Track.flac", "02 Track.flac", "cover.jpg"]
    lib2 = lib_of(s)
    assert lib2.get_album(gone.id) is None and lib2.get_album(keep.id) is not None
    with open(s.work_dir / "doubles" / "quarantined.tsv", encoding="utf-8") as fh:
        logged = list(csv.DictReader(fh, delimiter="\t"))
    assert [(x["to"], x["removed_album"], x["kept_album"], x["why"]) for x in logged] == [
        (str(qdir), str(gone.id), str(keep.id), "identical")]  # fmt: skip
    row = doubles.view(doubles.get(w.conn, rid))
    assert row["state"] == "quarantined" and row["copies"][1]["quarantined_to"] == str(qdir)
    t = w.conn.execute("SELECT args FROM tasks WHERE kind = 'delete-plan' ORDER BY id DESC").fetchone()
    assert json.loads(t["args"]) == {"kind": "doubles-free", "target": str(qdir)}
    # an open row has nothing to move
    oid = insert_row(w.conn, [copy(1, "/a", "keep"), copy(2, "/b", "different")], mbid=M[2])
    assert client.post(f"/api/v1/doubles/{oid}/quarantine", json={}, headers=ME).json()["rule"] == "nothing-to-move"


# --- doubles-free --------------------------------------------------------------------------------


def quarantined(s, folder, kept, why):
    logp = s.work_dir / "doubles" / "quarantined.tsv"
    rows = [] if logp.exists() else [doubles.LOG_HEADER]
    rows.append([db.now(), "album", "/was/here", str(folder), M[1], "99", str(kept), "/kept", why])
    picks.append_tsv(str(logp), rows)


@needs_tools
def test_doubles_free_refuses_a_copy_whose_audio_is_not_in_the_kept_album(tmp_path):
    s = make_settings(tmp_path)
    conn = db.open_db(s.app_db)
    lib = lib_of(s)
    kept = add(lib, tones(s.library_dir / "Band" / "1999 - Record", "flac", fixtures.FLAC), M[1])
    Q = s.music_root / "_doubles" / "Band"
    other = Q / "1999 - Record [B]"
    tones(other, "flac", fixtures.FLAC, (440, 660))
    quarantined(s, other, kept.id, "identical")
    did = deletes.plan_now(conn, s, "doubles-free", str(other), "alice")
    d = deletes.view(deletes.get(conn, did))
    assert d["state"] == "nothing" and "1 of 2 audio files are not in the kept copy" in d["summary"]
    assert any("02 Track.flac" in c for c in d["checks"])
    # the same audio: its files, listed with their sizes
    same = Q / "1999 - Record [2]"
    shutil.copytree(s.library_dir / "Band" / "1999 - Record", same)
    quarantined(s, same, kept.id, "identical")
    did = deletes.plan_now(conn, s, "doubles-free", str(same), "alice")
    d = deletes.view(deletes.get(conn, did), files=True)
    assert d["state"] == "planned" and d["files"] == 2 and all(f["size"] > 0 for f in d["files_list"])
    # a person chose to drop the other copy: it may go though its audio differs
    quarantined(s, other, kept.id, "your pick")
    did = deletes.plan_now(conn, s, "doubles-free", str(other), "alice")
    assert deletes.get(conn, did)["state"] == "planned"
    # outside the quarantine: never
    did = deletes.plan_now(conn, s, "doubles-free", str(s.library_dir / "Band" / "1999 - Record"), "alice")
    assert deletes.get(conn, did)["state"] == "nothing"


# --- an earlier tool's state ------------------------------------------------------------------------


def write_tsv(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as fh:
        csv.writer(fh, delimiter="\t", lineterminator="\n").writerows(rows)


def test_import_doubles_takes_quarantined_and_resolve(tmp_path):
    s = make_settings(tmp_path)
    conn = db.open_db(s.app_db)
    old = tmp_path / "old" / "doubles"
    here = s.music_root / "_doubles" / "Band" / "1999 - Record [2]"
    here.mkdir(parents=True)
    (here / "01 Track.flac").write_bytes(b"x")
    freed = s.music_root / "_doubles" / "Band" / "2000 - Other [2]"
    write_tsv(old / "quarantined.tsv", [doubles.LOG_HEADER,
              ["t", "album", "/lib/Band/1999 - Record [2]", str(here), M[1], "2", "1", "/lib/Band/1999 - Record",
               "identical"],
              ["t", "album", "/lib/Band/2000 - Other [2]", str(freed), M[2], "4", "3", "/lib/Band/2000 - Other",
               "upgrade"]])  # fmt: skip
    write_tsv(old / "resolve.tsv", [
        ["mbid", "verdict", "keep_id", "keep_dir", "extra_id", "extra_dir", "tracks", "formats", "note"],
        [M[3], "different", "5", "/lib/Band/2001 - Third", "6", "/lib/Band/2001 - Third [B]", "9", "FLAC",
         "FLAC vs kept FLAC; 2 of 9 tracks' audio also in the kept copy"],
        [M[4], "identical", "7", "/lib/Band/2002 - Fourth", "8", "/lib/Band/2002 - Fourth [2]", "9", "FLAC",
         ""]])  # fmt: skip
    write_tsv(old / "doubles.tsv", [
        ["mbid", "album_id", "albumartist", "album", "tracks", "formats", "wave", "wave_folder", "intake", "dir"],
        [M[3], "5", "Band", "Third", "10", "FLAC", "2", "Band", "", "/lib/Band/2001 - Third"]])  # fmt: skip

    dry = doubles.import_doubles(conn, s, str(tmp_path / "old"))
    assert dry["doubles-free plans queued"] == 1 and dry["open decisions"] == 1
    assert dry["quarantined folders not there (freed)"] == 1
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM doubles").fetchone()[0] == 0

    out = doubles.import_doubles(conn, s, str(tmp_path / "old"), apply=True, who="cli")
    assert out["rows appended to this app's quarantined.tsv"] == 2
    t = conn.execute("SELECT args, who FROM tasks WHERE kind = 'delete-plan'").fetchall()
    assert [json.loads(x["args"]) for x in t] == [{"kind": "doubles-free", "target": str(here)}]
    row = rows_by_mbid(conn, "import")[M[3]]
    assert row["state"] == "open" and row["keep"] == "album:5"
    assert [(c["id"], c["verdict"]) for c in row["copies"]] == [("album:5", "keep"), ("album:6", "different")]
    assert row["copies"][0]["source"] == "wave 2" and row["copies"][0]["tracks"] == 10
    assert M[4] not in rows_by_mbid(conn, "import")
    with open(s.work_dir / "doubles" / "quarantined.tsv", encoding="utf-8") as fh:
        assert len(list(csv.DictReader(fh, delimiter="\t"))) == 2
    # again: nothing new
    again = doubles.import_doubles(conn, s, str(tmp_path / "old"), apply=True, who="cli")
    assert again["doubles-free planned already"] == 1 and again["decisions there already"] == 1
    assert again["rows appended to this app's quarantined.tsv"] == 0
    assert conn.execute("SELECT COUNT(*) FROM doubles").fetchone()[0] == 1


@needs_tools
def test_a_better_copy_on_a_card_is_told_from_an_equal_one(tmp_path):
    """The library's rates are whole numbers here, not `beet ls`'s "44kHz"
    and "320kbps": a FLAC copy of an MP3 album goes in, an equal one is a
    double."""
    s = make_settings(tmp_path)
    lib = lib_of(s)
    mp3 = add(lib, dummies(s.library_dir / "Lossy", ext="mp3"), M[1], fmt="MP3", bitrate=320000)
    flac = add(lib, dummies(s.library_dir / "Lossless"), M[2])
    beets = picks.make_beets(s, "")
    mine = [str(p) for p in tones(tmp_path / "card", "flac", fixtures.FLAC)]
    (a,) = picks.in_library(beets, M[1], mine)
    assert (a["id"], a["upgrade"], a["there"], a["dir"]) == (mp3.id, True, True, str(s.library_dir / "Lossy"))
    (b,) = picks.in_library(beets, M[2], mine)
    assert (b["id"], b["upgrade"]) == (flac.id, False)
    assert picks.in_library(beets, M[1], mine[:1])[0]["upgrade"] is False  # fewer tracks: not an upgrade
    assert picks.in_library(beets, M[3], mine) == []


def test_a_disc_that_came_in_later_is_no_copy(tmp_path):
    """An MP3 disc 2 beside a FLAC disc 1 of the same release: the FLAC is
    better and has as many tracks, yet nothing of disc 2."""
    s = make_settings(tmp_path)
    conn, lib, L = db.open_db(s.app_db), lib_of(s), s.library_dir
    add(lib, dummies(L / "One"), M[1], disc=1)
    add(lib, dummies(L / "One [2]", ext="mp3"), M[1], fmt="MP3", bitrate=320000, disc=2)
    assert doubles.plan(conn, s).get("releases", 0) == 0 and rows_by_mbid(conn) == {}
    # disc 1 as MP3 too: a double, and that one may go; the lone disc 2 may not
    add(lib, dummies(L / "One [3]", ext="mp3"), M[1], fmt="MP3", bitrate=320000, disc=1)
    assert doubles.plan(conn, s)["releases"] == 1
    row = rows_by_mbid(conn)[M[1]]
    got = {os.path.basename(c["dir"]): (c["verdict"], c["note"]) for c in extra(row)}
    assert got["One [2]"] == ("different", "disc 2 is not in the kept copy")
    assert got["One [3]"][0] == "upgrade" and row["state"] == "open"
