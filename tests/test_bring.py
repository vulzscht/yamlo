"""Downloads: a release against the artist's old folder and the library;
brought in as hard links; old ones set aside, put back, deleted by a person
only after the import; and an import that leaves the seeded files as they were."""

import json
import os
import shutil
import sqlite3
import struct
import wave
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient
from test_beets import OFFLINE, make_torrent
from test_pipeline import NoNet, needs_tools, settings_for

from yamlo import audio, bring, db, deletes, fixtures, links, tasks
from yamlo.normalise.pcm import can_split, decode_raw
from yamlo.pipeline import Options, run_artist
from yamlo.web import create_app
from yamlo.worker import Worker


def tune(path, seconds, seed=1):
    """A small WAV with a length and a sound of its own."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(1)
        w.setframerate(1000)
        w.writeframes(bytes((i * seed) % 251 for i in range(int(seconds * 1000))))
    return path


@pytest.fixture
def s(settings, tmp_path):
    root = tmp_path / "music"
    for d in ("downloads", "library", "_work", "_torrents", "Band"):
        (root / d).mkdir(parents=True)
    s = replace(settings, music_root=root, downloads_dir=root / "downloads", library_dir=root / "library",
                torrents_dir=root / "_torrents", work_dir=root / "_work", min_free_bytes=0,
                root_skip=("downloads",))  # fmt: skip
    c = db.open_db(s.app_db)
    c.execute("INSERT INTO artists (name, status, updated) VALUES ('Band', 'stopped:decode', 'x')")
    c.close()
    return s


def work(s, until=5):
    """Run what is queued; the states."""
    w, out = Worker(s, "w"), []
    while len(out) < until and (state := w.run_once()):
        out.append(state)
    return out


def compared(s, artist="Band", also=()):
    app = TestClient(create_app(s))
    assert app.post(f"/api/v1/downloads/{artist}/compare", json={"also": list(also)}).status_code == 200
    assert work(s) == ["done"]
    return app, app.get(f"/api/v1/downloads/{artist}").json()


def seen(top) -> dict:
    return {str(p.relative_to(top)): (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_ino)
            for p in top.rglob("*") if p.is_file()}  # fmt: skip


def status(s, artist="Band", to=None):
    c = db.open_db(s.app_db)
    if to:
        c.execute("UPDATE artists SET status = ? WHERE name = ?", (to, artist))
    out = c.execute("SELECT status, note FROM artists WHERE name = ?", (artist,)).fetchone()
    c.close()
    return tuple(out) if out else None


def test_a_track_counts_by_its_audio_or_by_title_and_length(s):
    down, band = s.downloads_dir / "The BAND box", s.music_root / "Band"
    tune(down / "One" / "01 - Alpha.wav", 30)
    tune(down / "One" / "02 - Beta.wav", 40)
    tune(down / "One" / "03 - Gamma.wav", 50)
    tune(down / "One" / "04 - Track 04.wav", 20)
    tune(down / "Two" / "disc.wav", 90, 3)
    (down / "Two" / "disc.cue").write_text(
        'FILE "disc.wav" WAVE\n  TRACK 01 AUDIO\n    TITLE "Delta"\n    INDEX 01 00:00:00\n'
        '  TRACK 02 AUDIO\n    TITLE "Epsilon"\n    INDEX 01 00:35:00\n')  # fmt: skip
    tune(band / "Old" / "Alpha.wav", 33, 5)  # near enough
    tune(band / "Old" / "Beta.wav", 60, 5)  # another version
    shutil.copy(down / "One" / "03 - Gamma.wav", tune(band / "Old" / "renamed.wav", 1))  # the same file
    tune(band / "Old" / "09 - Track 04.wav", 20, 7)  # a number is no title
    tune(band / "Old" / "epsilon.wav", 54, 5)
    tune(band / "Old" / "Only here.wav", 10)
    tune(s.downloads_dir / "Else" / "x.wav", 10)
    _, r = compared(s)
    assert r["result"]["tops"] == ["The BAND box"]
    one, two = r["result"]["new"]
    assert (one["folder"], one["tracks"], one["old"], one["same"]) == ("The BAND box/One", 4, 2, 1)
    assert one["fresh"] == ["Beta", "Track 04"] and one["other_length"] == 1
    assert (two["tracks"], two["fresh"]) == (2, ["Delta"])
    rows = {t: by for t, by, *_ in r["result"]["old"][0]["rows"]}
    assert rows == {"Alpha": [0], "Beta": [], "renamed": [0], "Track 04": [], "epsilon": [1], "Only here": []}
    # a folder named otherwise: by hand, and kept for the next time
    _, r = compared(s, also=["Else"])
    assert r["result"]["tops"] == ["Else", "The BAND box"] and compared(s)[1]["also"] == ["Else"]


def test_a_broken_old_file_counts_only_against_the_same_bytes(s):
    down, old = s.downloads_dir / "Band", s.music_root / "Band" / "Old"
    for n, name in enumerate(["01_-_Band_-_Alpha.wav", "02_-_Band_-_Beta.wav"], 2):
        tune(down / name, 400, n)
        tune(old / name, 400, n)
    bad = old / "02_-_Band_-_Beta.wav"
    b = bytearray(bad.read_bytes())
    b[300_000] ^= 1  # went bad here, where no sample looks
    bad.write_bytes(b)
    (s.work_dir / "Band").mkdir()
    with open(s.work_dir / "Band" / "decode.tsv", "w") as fh:
        fh.writelines(f"{p}\t{p.stat().st_size}\tpcm\tstop\tit broke\n" for p in old.iterdir())
    r = compared(s)[1]["result"]
    assert (r["new"][0]["fresh"], r["new"][0]["mends"], r["new"][0]["pick"]) == (["Beta"], 1, True)
    assert r["old"][0]["broken"] == 2


def test_an_old_release_that_stays_counts(s):
    for n, d in enumerate(("Album", "Album again")):
        tune(s.music_root / "Band" / d / "Alpha.wav", 30, n + 2)
        tune(s.music_root / "Band" / d / f"Bonus {n}.wav", 9, n + 5)
    _, r = compared(s)
    assert [[row[4] for row in o["rows"]] for o in r["result"]["old"]] == [[[1], []], [[0], []]]
    c = db.open_db(s.app_db)
    assert bring.choose(c, s, "Band", [], ["Album"])["lost"] == {"Album": ["Bonus 0"]}
    both = bring.choose(c, s, "Band", [], ["Album", "Album again"])["lost"]
    c.close()
    assert both == {"Album": ["Alpha", "Bonus 0"], "Album again": ["Alpha", "Bonus 1"]}


def test_one_pressing_of_an_album_is_suggested():
    def new(*tracks):
        return [(k, n, False) for k, n in tracks]

    lacking = [new(("a", 30), ("b", 40)), new(("a", 31), ("b", 41), ("c", 9)), new(("d", 5)), [], new(("d", 60))]
    assert bring.suggest(lacking, [2, 3, 10, 4, 1]) == [1, 4]
    assert bring.suggest([new(("a", 30)), new(("a", 30))], [1, 1], {1}) == [1]
    assert bring.suggest([[("a", 30, True)], new(("b", 9))], [20, 20]) == [0]  # broken here


@needs_tools
def test_one_copy_of_each_album_is_ticked(s):
    for d in ("Album (2006)", "Album", "Else"):
        for n, t in enumerate(("Alpha", "Beta", "Gamma")):
            tune(s.downloads_dir / "Band" / d / f"{t if d != 'Else' else t[::-1]}.wav", 30 + 9 * n, n + 2)
    tune(s.downloads_dir / "Band" / "Album (2006)" / "Bonus <b>.wav", 20, 7)
    tune(s.music_root / "Band" / "Old" / "Alpha.wav", 30, 9)
    app, r = compared(s)
    new = {x["folder"]: x for x in r["result"]["new"]}
    assert {f: x["pick"] for f, x in new.items()} == {
        "Band/Album": False, "Band/Album (2006)": True, "Band/Else": True}  # fmt: skip
    assert new["Band/Album (2006)"]["copies"][0]["more"] == [] and new["Band/Album"]["copies"][0]["copies"] == 2
    page = app.get("/downloads/Band").text
    assert "2 copies of one album" in page and "One copy only" in page and "Bonus &lt;b" in page
    assert page.count('data-bring="') == 3


@needs_tools
def test_every_pressing_is_ticked_for_a_music_lover(s):
    down = s.downloads_dir / "Band"
    for k, d in enumerate(("Album (1989)", "Album (2006)", "Album (stored)")):
        for n, t in enumerate(("Alpha", "Beta", "Gamma")):
            tune(down / d / f"{t}.wav", 30 + 9 * n, 2 + n + 3 * k)
    shutil.copytree(down / "Album (1989)", down / "Album (1989) again")
    shutil.copytree(down / "Album (2006)", down / "Album (2006) going")
    (down / "Album (2006) going" / "Delta.wav.part").write_bytes(b"x")
    app, r = compared(s)
    new = {x["folder"].split("/")[1]: x for x in r["result"]["new"]}
    assert r["every"] is False and sum(x["pick"] for x in new.values()) == 1 and r["summary"]["every"] == 3
    # the same audio twice comes in once, one that is not finished not at all
    first = [new[d]["every"] for d in ("Album (1989)", "Album (1989) again")]
    assert sorted(first) == [False, True] and not new["Album (2006) going"]["every"]
    assert new["Album (2006)"]["every"] and new["Album (stored)"]["every"]
    page = app.get("/downloads/Band").text
    assert "a music lover" in page and page.count("checked>") == 1
    assert app.post("/api/v1/downloads", json={}).status_code == 422
    assert app.post("/api/v1/downloads", json={"every": True}).json() == {"every": True}
    page = app.get("/downloads/Band").text
    assert page.count("checked>") == 4 and "3 pressings to bring in" in app.get("/downloads").text  # and the switch
    # a comparison from before knows one copy only, and says so
    c = db.open_db(s.app_db)
    old = json.loads(c.execute("SELECT result FROM brings").fetchone()["result"])
    for x in old["new"]:
        del x["every"]
    c.execute("UPDATE brings SET result = ?", (json.dumps(old),))
    c.close()
    page = app.get("/downloads/Band").text
    assert page.count("checked>") == 2 and "compare again first" in page
    assert app.post("/api/v1/downloads", json={"every": False}).json() == {"every": False}


def dsf(path, seconds, rate=64000):
    """A stereo DSF of silence: 1-bit audio."""
    n = -(-seconds * rate // 8 // 4096) * 4096 * 2
    head = struct.pack("<4sQQQ", b"DSD ", 28, 92 + n, 0)
    fmt = struct.pack("<4sQ6IQII", b"fmt ", 52, 1, 0, 2, 2, rate, 1, seconds * rate, 4096, 0)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(head + fmt + struct.pack("<4sQ", b"data", 12 + n) + b"\x69" * n)
    return path


@needs_tools
def test_a_dsd_image_is_not_ticked_and_says_why(s):
    down = s.downloads_dir / "Band"
    cue, at = 'FILE "disc.wav" WAVE\n', 0
    for n, t in enumerate(("Alpha", "Beta", "Gamma")):
        tune(down / "Album" / f"{t}.wav", 30 + 9 * n, n + 2)
        dsf(down / "Tracks" / f"{t[::-1]}.dsf", 30 + 9 * n)
        cue += f'  TRACK 0{n + 1} AUDIO\n    TITLE "{t}"\n    INDEX 01 {at // 60:02d}:{at % 60:02d}:00\n'
        at += 30 + 9 * n
    image = dsf(down / "Album 2LP" / "disc.dsf", at)
    (down / "Album 2LP" / "disc.cue").write_text(cue)
    (down / "Album 2LP" / "Extra.txt").write_text("x")
    app, r = compared(s)
    new = {x["folder"].split("/")[1]: x for x in r["result"]["new"]}
    # separate DSD tracks are left as they are by the import: ticked as ever
    assert {f: (x["tracks"], x["unsplit"], x["pick"]) for f, x in new.items()} == {
        "Album": (3, False, True), "Album 2LP": (3, True, False), "Tracks": (3, False, True)}  # fmt: skip
    assert new["Album 2LP"]["adds"] is False and new["Album 2LP"]["copies"][0]["copies"] == 2
    assert app.get("/downloads/Band").text.count("a disc that neither plays whole nor can be cut") == 1
    # ticked by hand it still comes in; the split itself says no
    assert not can_split(str(image))
    with pytest.raises(RuntimeError, match="8-bit source"):
        decode_raw(str(image), str(s.work_dir / "raw"))
    with wave.open(str(s.work_dir / "cd.wav"), "wb") as w:
        w.setparams((2, 2, 44100, 0, "NONE", ""))
        w.writeframes(bytes(4 * 44100))
    assert can_split(str(s.work_dir / "cd.wav"))


def test_the_library_counts_too(s, tmp_path):
    lib = tmp_path / "beets.db"
    c = sqlite3.connect(lib)
    c.execute("CREATE TABLE items (id INTEGER, title TEXT, length REAL, path BLOB, albumartist TEXT, artist TEXT)")
    c.execute("INSERT INTO items VALUES (1, 'Alpha (Remastered)', 31.5, ?, 'BÄND', 'x')", (b"a.mp3",))
    c.execute("INSERT INTO items VALUES (1, 'Beta', 40, ?, 'Somebody', 'x')", (b"b.flac",))
    c.commit()
    c.close()
    s = replace(s, beets_library=lib)
    tune(s.downloads_dir / "Band" / "Alpha.wav", 30)
    tune(s.downloads_dir / "Band" / "Beta.wav", 40)
    tune(s.music_root / "Band" / "Old" / "Alpha.wav", 30, 9)
    r = compared(s)[1]["result"]
    assert r["new"][0]["library"] == 1 and r["new"][0]["fresh"] == ["Beta"]
    title, by, shelved, as_good, beside = r["old"][0]["rows"][0]
    assert (title, by, shelved, as_good, beside) == ("Alpha", [0], True, True, [])


def test_what_an_import_filed_under_other_names_is_there_too(s, tmp_path):
    shelf = tmp_path / "shelf"
    down = s.downloads_dir / "Band"
    for n, name in enumerate(("Alpha", "Beta", "Gamma", "Delta", "Omega")):
        tune(down / name / f"{name}.wav", 20 + 10 * n, n)
    items = [("Alpha", "Side Project/One/01.wav", 20), ("[untitled]", "Side Project/Two/01.wav", 30),
             ("Gamma", "Various Artists/Three/01.wav", 40), ("Delta", "Various Artists/Not ours/01.wav", 50),
             ("Omega", "Somebody/Else/01.wav", 60)]  # fmt: skip
    for n, (_, rel, seconds) in enumerate(items):
        tune(shelf / rel, seconds, n)
    lib = tmp_path / "beets.db"
    c = sqlite3.connect(lib)
    c.execute("CREATE TABLE items (id INTEGER, title TEXT, length REAL, path BLOB, albumartist TEXT, artist TEXT)")
    # beets keeps a path in full, or from the library's folder
    c.executemany("INSERT INTO items VALUES (1, ?, ?, ?, 'x', 'x')",
                  [(t, n, os.fsencode(p if i else str(shelf / p))) for i, (t, p, n) in enumerate(items)])  # fmt: skip
    c.commit()
    c.close()
    s = replace(s, beets_library=lib, library_dir=shelf)

    def fresh() -> dict:
        return {x["folder"].split("/")[-1]: bool(x["fresh"]) for x in compared(s)[1]["result"]["new"]}

    assert set(fresh().values()) == {True}  # nobody imported it from here
    for work_of, rel in (("Band", items[0][1]), ("Band (2)", items[2][1]), ("Bandana", items[4][1])):
        log = s.work_dir / work_of / "beets" / "moves.tsv"
        log.parent.mkdir(parents=True)
        log.write_text(f"t\tmove\t/from/{work_of}\t{shelf / rel}\n")
    got = fresh()
    assert got == {"Alpha": False, "Beta": False, "Gamma": False, "Delta": True, "Omega": True}


def test_links_come_in_and_old_ones_wait_for_a_person(s):
    down, band = s.downloads_dir / "Band - All", s.music_root / "Band"
    tune(down / "New" / "CD1" / "Alpha.wav", 30)
    tune(down / "New" / "CD2" / "Beta.wav", 40)
    (down / "New" / "Scans").mkdir()
    (down / "New" / "Scans" / "front.jpg").write_bytes(b"jpg")
    (down / "New" / ".DS_Store").write_bytes(b"x")
    tune(band / "Sets" / "Old" / "Alpha.wav", 30, 5)
    tune(band / "Sets" / "Old" / "Rare.wav", 12, 5)
    h = make_torrent(band / "Sets" / "Old" / "old.torrent", "Old", ["Alpha.wav"])
    (band / "Sets" / "Old" / "bad.torrent").write_bytes(b"no torrent")
    tune(band / "Stays" / "Live.wav", 70)
    before = seen(s.downloads_dir)
    app, r = compared(s)
    assert [x["folder"] for x in r["result"]["old"]] == ["Sets/Old", "Stays"]
    for bad in ({}, {"bring": ["Nope"]}, {"drop": ["../downloads"]}, {"bring": ["Stays"]}):
        assert app.post("/api/v1/downloads/Band/bring", json=bad).status_code == 422
    body = {"bring": ["Band - All/New"], "drop": ["Sets/Old"]}
    assert app.post("/api/v1/downloads/Band/bring", json=body).json()["folder"] == "Band"
    assert app.post("/api/v1/downloads/Band/bring", json=body).status_code == 409
    assert work(s) == ["done", "done"]  # and compared again
    assert seen(s.downloads_dir) == before
    mine = band / "Band - All" / "New"
    assert sorted(seen(mine)) == ["CD1/Alpha.wav", "CD2/Beta.wav", "Scans/front.jpg"]
    assert os.path.samefile(mine / "CD1" / "Alpha.wav", down / "New" / "CD1" / "Alpha.wav")
    assert sorted(p.name for p in band.iterdir()) == ["Band - All", "Stays"]
    away = s.work_dir / "Band" / "replaced"
    assert sorted(seen(away)) == ["Sets/Old/Alpha.wav", "Sets/Old/Rare.wav", "Sets/Old/bad.torrent",
                                  "Sets/Old/old.torrent"]  # fmt: skip
    assert (s.torrents_dir / f"{h}.torrent").exists()
    assert status(s) == ("queued", "1 releases linked from the downloads; 1 old ones set aside")
    r = app.get("/api/v1/downloads/Band").json()
    assert r["result"]["new"][0]["here"] and [x["folder"] for x in r["result"]["old"]] == ["Stays"]
    assert app.post("/api/v1/downloads/Band/bring", json={"bring": body["bring"]}).status_code == 422  # there already

    def plan():
        t = app.post("/api/v1/deletes/plan", json={"kind": "replaced", "target": "Band"}).json()["task"]
        state = work(s, 1)[0]
        c = db.open_db(s.app_db)
        did = deletes.plan_task(c, t)[1]
        p = json.loads(deletes.get(c, did)["plan"]) if did else None
        c.close()
        return state, did, p

    assert plan()[0] == "stopped"  # not imported yet
    # put back, and set aside again
    assert app.post("/api/v1/downloads/Band/put-back", json={"folder": "Sets"}).status_code == 404
    assert app.post("/api/v1/downloads/Band/put-back", json={"folder": "Sets/Old"}).status_code == 200
    assert work(s) == ["done", "done"] and (band / "Sets" / "Old" / "Rare.wav").exists() and not away.exists()
    assert app.post("/api/v1/downloads/Band/bring", json={"drop": ["Sets/Old"]}).status_code == 200
    assert work(s) == ["done", "done"]
    status(s, to="imported")
    state, did, p = plan()
    assert state == "done" and any("1 tracks found nowhere else: Rare" in x for x in p["checks"])
    assert sorted(os.path.basename(f["path"]) for f in p["files"]) == ["Alpha.wav", "Rare.wav", "old.torrent"]
    c = db.open_db(s.app_db)
    tasks.enqueue(c, "delete-run", {"delete": did})
    c.close()
    assert work(s, 1) == ["done"] and sorted(seen(away)) == ["Sets/Old/bad.torrent"]
    assert seen(s.downloads_dir) == before and (band / "Stays" / "Live.wav").exists()


def test_an_artist_imported_before_gets_a_second_folder(s):
    tune(s.downloads_dir / "Band new" / "Alpha.wav", 30)
    tune(s.music_root / "Band" / "Left" / "Beta.wav", 30)
    (s.work_dir / "Band" / "beets").mkdir(parents=True)
    (s.work_dir / "Band" / "beets" / "moves.tsv").write_text("")
    status(s, to="freed")
    app, r = compared(s)
    assert r["ran_before"] and r["target"] == "Band (2)"
    assert app.post("/api/v1/downloads/Band/bring", json={"drop": ["Left"]}).status_code == 422
    assert app.post("/api/v1/downloads/Band/bring", json={"bring": ["Band new"]}).json()["folder"] == "Band (2)"
    assert work(s) == ["done", "done"]
    assert (s.music_root / "Band (2)" / "Band new" / "Alpha.wav").exists() and status(s, "Band (2)")[0] == "queued"
    assert status(s)[0] == "freed"


def test_what_is_refused(s):
    tune(s.downloads_dir / "Band" / "A" / "Alpha.wav", 30)
    (s.downloads_dir / "Band" / "A" / "Beta.wav.!qB").write_bytes(b"x")
    tune(s.downloads_dir / "Band" / "B" / "Beta.wav", 30)
    tune(s.music_root / "Band" / "Band" / "B" / "Other.wav", 44, 9)
    app, r = compared(s)
    assert r["result"]["new"][0]["unfinished"]
    assert app.post("/api/v1/downloads/Band/bring", json={"bring": ["Band/A"]}).status_code == 422
    for bad in ("downloads", ".x", "_work"):
        assert app.post(f"/api/v1/downloads/{bad}/compare", json={}).status_code == 422
    assert app.post("/api/v1/downloads/Band/compare", json={"also": ["../Band"]}).status_code == 422
    c = db.open_db(s.app_db)
    t = tasks.enqueue(c, "artist", {"artist": "Band"})
    assert app.post("/api/v1/downloads/Band/bring", json={"bring": ["Band/B"]}).status_code == 422
    c.execute("UPDATE tasks SET state = 'stopped' WHERE id = ?", (t,))
    c.close()
    # an old folder of the same name stays, the new one goes beside it
    assert app.post("/api/v1/downloads/Band/bring", json={"bring": ["Band/B"]}).status_code == 200
    assert work(s) == ["done", "done"]
    assert sorted(p.name for p in (s.music_root / "Band" / "Band").iterdir()) == ["B", "B (downloads)"]
    page = app.get("/downloads/Band").text
    assert "not finished" in page and "brought in" in page and "/downloads/Band" in app.get("/downloads").text


def test_a_restart_in_the_middle_goes_on(s):
    for n in "AB":
        tune(s.downloads_dir / "Band" / n / f"{n}.wav", 30, ord(n))
    tune(s.music_root / "Band" / "Old" / "C.wav", 30, 9)
    args = {"artist": "Band", "target": "Band", "bring": ["Band/A", "Band/B"], "drop": ["Old"], "lost": {}}
    compared(s)
    # the first turn got this far: one in, one half linked, the old one aside
    bring.set_aside(s, "Band", "Old")
    top = s.music_root / "Band"
    bring.link_tree(str(s.downloads_dir / "Band" / "A"), str(top / "Band" / "A"))
    bring.link_tree(str(s.downloads_dir / "Band" / "B"), str(top / bring.HOLD / "1"))
    c = db.open_db(s.app_db)
    tasks.enqueue(c, bring.BRING, args)
    c.close()
    assert work(s) == ["done", "done"]
    assert sorted(seen(top)) == ["Band/A/A.wav", "Band/B/B.wav"] and not (top / bring.HOLD).exists()


def test_names_stay_text_in_the_page(s):
    tune(s.downloads_dir / "Band </script><b>x" / "<i>Alpha.wav", 30)
    app, _ = compared(s)
    for page in ("/downloads", "/downloads/Band"):
        text = app.get(page).text
        assert "</script><b>" not in text and "<i>Alpha" not in text


def test_an_own_copy_leaves_the_other_name_alone(tmp_path):
    a, b = tune(tmp_path / "seed" / "a.wav", 5), tmp_path / "b.wav"
    os.link(a, b)
    was = seen(tmp_path / "seed")
    assert set(links.shared(str(tmp_path / "seed"))) == {links.inode(a.stat())}
    links.own_copy(str(b))
    assert b.read_bytes() == a.read_bytes() and not os.path.samefile(a, b) and a.stat().st_nlink == 1
    b.write_bytes(b"tagged")
    assert seen(tmp_path / "seed") == was and sorted(os.listdir(tmp_path)) == ["b.wav", "seed"]


@needs_tools
def test_an_import_from_links_never_writes_to_the_downloads(tmp_path):
    made = fixtures.make(tmp_path / "made")
    down = tmp_path / "music" / "downloads" / "Fixtures"
    down.mkdir(parents=True)
    for n in ("2001 - Image Album", "2002 - WavPack Image", "2003 - MP3 Image", "2004 - Twins", "2006 - Mojibake",
              "2009 - Two Discs"):  # fmt: skip
        shutil.copytree(made / n, down / n)
        (down / n / "scan.jpg").write_bytes(b"jpg " + n.encode())
        (down / n / "rip.log").write_text(n)
    top = tmp_path / "music" / "Fixture Artist"
    bring.link_tree(str(down), str(top))
    # a link whose other name is not in the downloads is left alone
    other = tmp_path / "elsewhere.flac"
    shutil.copy(down / "2004 - Twins" / "01 One.flac", other)
    (top / "2008 - Linked").mkdir()
    os.link(other, top / "2008 - Linked" / "01 One.flac")
    before = seen(down)
    s = settings_for(tmp_path, downloads_dir=tmp_path / "music" / "downloads", root_skip=("downloads",))
    opts = Options(as_is=True, plugins=OFFLINE, sets={"wave": "test"})
    assert run_artist(s, "Fixture Artist", Options(plan=True), out=str(tmp_path / "plan"), say=print) == "planned"
    assert seen(down) == before
    said = []
    assert run_artist(s, "Fixture Artist", opts, say=said.append, lookups=NoNet()) == "ok", "\n".join(said)
    assert any(x.split("] ", 1)[1].startswith("links: ") for x in said)
    assert seen(down) == before
    # what the library has is its own; the discs in one file wait uncut, the
    # seeded files still
    theirs = {v[2] for v in before.values()}
    landed = [p for p in (tmp_path / "library").rglob("*") if p.suffix in (".flac", ".mp3", ".wv", ".m4a")]
    assert len(landed) == 7 and not theirs & {p.stat().st_ino for p in landed}
    kept = tmp_path / "inbox" / "Fixture Artist"
    assert os.path.samefile(kept / "2001 - Image Album" / "image.flac", down / "2001 - Image Album" / "image.flac")
    assert os.path.samefile(top / "2008 - Linked" / "01 One.flac", other)


@needs_tools
def test_a_flac_that_ends_a_moment_early(tmp_path):
    def flac(name, missing, md5=False, cut=False):
        p = tmp_path / name
        fixtures.tone(p, 3.0, 440, fixtures.FLAC)
        b = bytearray(p.read_bytes())
        total = int.from_bytes(b[22:26], "big") + missing  # STREAMINFO: the low half of the sample count
        b[22:26] = total.to_bytes(4, "big")
        if not md5:
            b[26:42] = bytes(16)
        if cut:
            b[len(b) // 2] ^= 0xFF
        p.write_bytes(b)
        return str(p)

    short = flac("short.flac", 900)
    assert audio.flac_short(short) == 900 and audio.flac_sound(short) and not audio.flac_ok(short)
    assert "900 samples early" in audio.decode_verdict(short, 1, "flac", None)
    for bad in (flac("lost.flac", 20000), flac("md5.flac", 900, md5=True), flac("hurt.flac", 900, cut=True)):
        assert audio.flac_short(bad) == 0 and not audio.flac_sound(bad)
        assert audio.decode_verdict(bad, 1, "flac", None) == "stop"
    assert audio.flac_short(flac("whole.flac", 0)) == 0
