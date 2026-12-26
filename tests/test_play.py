"""Just play: a folder hard-linked as it is, with a clean cue per disc image
and a cover; the source never written; titles of sets and pressings; the
marker; taking it out, refused for a last copy; the page and its API."""

import json
import os
import wave
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from yamlo import artists, db, deletes, play, tasks
from yamlo.normalise.cue import parse_cue_text
from yamlo.web import create_app
from yamlo.worker import Worker, ensure_schedules

SECONDS = 9


def image(path, seconds=SECONDS):
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(44100)
        w.writeframes(os.urandom(4 * 44100) * seconds)


def sheet(path, file, title="Album", artist="Band", names=("One", "Two", "Three"), enc="utf-8", at=(0, 3, 6)):
    text = f'PERFORMER "{artist}"\nTITLE "{title}"\nFILE "{file}" WAVE\n'
    for n, (name, s) in enumerate(zip(names, at, strict=False), 1):
        text += f'  TRACK {n:02d} AUDIO\n    TITLE "{name}"\n    PERFORMER "{artist}"\n    INDEX 01 00:{s:02d}:10\n'
    path.write_bytes(text.encode(enc))


def picture(path, size=(600, 600), color="red"):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path)


@pytest.fixture
def s(settings, tmp_path):
    root = tmp_path / "music"
    for d in ("downloads", "library", "_play"):
        (root / d).mkdir(parents=True)
    return replace(settings, music_root=root, downloads_dir=root / "downloads", library_dir=root / "library",
                   play_dir=root / "_play", work_dir=root / "_work", min_free_bytes=0)  # fmt: skip


def snapshot(folder):
    return {p: (os.lstat(p).st_size, os.lstat(p).st_mtime_ns) for p in sorted(folder.rglob("*"))}


def cue_of(path):
    raw = path.read_bytes()
    return raw.decode("utf-8"), parse_cue_text(raw.decode("utf-8"))


def put(s, source):
    c = db.open_db(s.app_db)
    play.queue(c, s, str(source), "me")
    w = Worker(s, "w")
    state = w.run_once()
    t = c.execute("SELECT * FROM tasks WHERE kind = 'play' ORDER BY id DESC LIMIT 1").fetchone()
    row = c.execute("SELECT * FROM plays").fetchone()
    c.close()
    return state, t, json.loads(row["summary"]) if row else None


def test_an_image_whose_cue_names_the_wav_in_cp1251(s):
    src = s.downloads_dir / "Rip"
    image(src / "disc.wav")
    os.rename(src / "disc.wav", src / "Band - Диск.wav")
    sheet(src / "Band - Диск.cue", "Band - Диск.ape", "Кириллица", "Группа", ("Раз", "Два", "Три"), "cp1251")
    picture(src / "Covers" / "Back.jpg")
    picture(src / "Covers" / "Face.jpg", color="blue")
    before = snapshot(src)
    state, _, got = put(s, src)
    assert state == "done"
    assert snapshot(src) == before
    out = s.play_dir / "Rip"
    assert sorted(os.listdir(out)) == ["Band - Диск.cue", "Band - Диск.wav", "cover.jpg"]
    assert os.path.samefile(src / "Band - Диск.wav", out / "Band - Диск.wav")
    _, p = cue_of(out / "Band - Диск.cue")
    assert p["album"]["title"] == "Кириллица" and p["album"]["performer"] == "Группа"
    f = p["files"][0]
    assert f["file"] == "Band - Диск.wav"
    assert [(t["n"], t["title"], t["idx"][1]) for t in f["tracks"]] == [
        (1, "Раз", 10),
        (2, "Два", 235),
        (3, "Три", 460),
    ]
    r, _, b = Image.open(out / "cover.jpg").getpixel((5, 5))
    assert b > 200 > r  # Face, not Back
    assert (got["images"], got["tracks"], got["covers"], got["no_cover"], got["notes"]) == (1, 3, 1, [], [])


def test_again_is_harmless_and_keeps_a_cover_put_there(s):
    src = s.downloads_dir / "Rip"
    image(src / "a.wav")
    sheet(src / "a.cue", "a.wav")
    assert put(s, src)[2]["no_cover"] == ["."]
    picture(s.play_dir / "Rip" / "cover.jpg", color="green")
    kept = (s.play_dir / "Rip" / "cover.jpg").read_bytes()
    picture(src / "front.jpg")
    image(src / "bonus" / "01 x.wav")
    state, _, got = put(s, src)
    assert state == "done" and got["linked"] == 1 and got["files"] == 2
    assert (s.play_dir / "Rip" / "cover.jpg").read_bytes() == kept


def test_two_discs_are_one_album_with_disc_numbers(s):
    src = s.downloads_dir / "Live [2 CD]"
    for n, title in ((1, "Live (ABC 5169)"), (2, "Live (ABC 5170)")):
        image(src / f"CD {n}" / "x.wav")
        sheet(src / f"CD {n}" / "x.cue", "x.wav", title)
    picture(src / "front.jpg")
    _, _, got = put(s, src)
    for n in (1, 2):
        text, p = cue_of(s.play_dir / "Live [2 CD]" / f"CD {n}" / "x.cue")
        assert p["album"]["title"] == "Live"
        assert f"REM DISCNUMBER {n}\nREM TOTALDISCS 2\n" in text
        assert (s.play_dir / "Live [2 CD]" / f"CD {n}" / "cover.jpg").is_file()
    assert got["covers"] == 2


SIDES = """PERFORMER "Band"
TITLE "Record"
FILE "side A.wav" WAVE
  TRACK 01 AUDIO
    TITLE "One"
    INDEX 01 00:00:00
  TRACK 02 AUDIO
    TITLE "Two"
    INDEX 01 00:04:00
FILE "side B.wav" WAVE
  TRACK 03 AUDIO
    TITLE "Three"
    INDEX 01 00:00:00
"""


def test_a_record_side_with_one_track_has_its_title_too(s):
    src = s.downloads_dir / "Record [LP]"
    for side in "AB":
        image(src / f"side {side}.wav")
    (src / "LP.cue").write_text(SIDES)
    _, _, got = put(s, src)
    assert (got["images"], got["tracks"]) == (2, 3)
    text, p = cue_of(s.play_dir / "Record [LP]" / "side B.cue")
    assert p["album"]["title"] == "Record" and [t["title"] for t in p["files"][0]["tracks"]] == ["Three"]
    assert "REM DISCNUMBER 2\nREM TOTALDISCS 2\n" in text


@pytest.mark.parametrize("titles, want", [
    (["Box (CD1)", "Box (CD2)"], "Box"), (["Box, Disc 1 of 2", "Box, Disc 2 of 2"], "Box"), (["Same", "Same"], "Same"),
    (["Breaker", "Restless"], ""), (["Live [A 1]", "Live [A 2]"], "Live"), (["CD 1", "CD 2"], ""),
])  # fmt: skip
def test_the_title_of_a_set(titles, want):
    assert play._set_title(titles) == want


def test_pressings_of_one_title_stay_apart(s):
    src = s.downloads_dir / "Discography"
    for d in ("1979 First [1995 X UK]", "1979 First [2005 Y Germany]", "1981 Second [1992 X]"):
        image(src / d / "x.wav")
        sheet(src / d / "x.cue", "x.wav", "Second" if "Second" in d else "First")
    put(s, src)
    titles = {cue_of(p)[1]["album"]["title"] for p in (s.play_dir / "Discography").rglob("*.cue")}
    assert titles == {"First [1995 X UK]", "First [2005 Y Germany]", "Second"}


def test_what_cannot_play_as_tracks_is_said(s):
    src = s.downloads_dir / "Odd"
    image(src / "bad.wav")
    sheet(src / "bad.cue", "bad.wav", at=(0, 6, 3))
    image(src / "short" / "s.wav", 2)
    sheet(src / "short" / "s.cue", "s.wav")
    _, _, got = put(s, src)
    assert got["images"] == 0 and got["tracks"] == 2
    assert sorted(n.split(":")[0] for n in got["notes"]) == ["bad.wav", "short/s.wav"]
    assert not list(s.play_dir.rglob("*.cue"))


def test_front_is_square_and_never_a_back(tmp_path):
    a = tmp_path / "a"
    picture(a / "Cover_back.jpg")
    picture(a / "cd.jpg")
    assert play.front(str(a), "") == ""
    picture(a / "Cover_for_player.jpg")
    assert play.front(str(a), "") == "Cover_for_player.jpg"
    picture(a / "scans" / "front.jpg", (1200, 600))
    assert play.front(str(a), "") == "Cover_for_player.jpg"
    picture(a / "scans" / "folder.jpg")
    assert play.front(str(a), "") == "scans/folder.jpg"
    b = tmp_path / "b"
    picture(b / "Booklet (inside).jpg")
    picture(b / "Matrix.jpg")
    picture(b / "Band - Album.jpg")
    assert play.front(str(b), "", ("Band - Album",)) == "Band - Album.jpg"
    os.unlink(b / "Band - Album.jpg")
    picture(b / "Booklet (front).jpg")
    assert play.front(str(b), "") == "Booklet (front).jpg"


def test_only_downloads_and_artist_folders(s, tmp_path):
    (tmp_path / "elsewhere").mkdir()
    (s.music_root / "Band" / "Album").mkdir(parents=True)
    assert play.place(s, "Band/Album")[1] == os.path.join("Band", "Album")
    for bad in ("downloads", "library", "_play", "..", "../elsewhere", "nothing", "", "Band/../library"):
        with pytest.raises(play.Refused):
            play.place(s, bad)
    assert artists.skipped("_play", s)


def test_one_album_artist_for_a_folder(s):
    src = s.downloads_dir / "Discography"
    image(src / "1 First" / "x.wav")
    sheet(src / "1 First" / "x.cue", "x.wav", "First", "Band")
    image(src / "2 Duo" / "y.wav")
    sheet(src / "2 Duo" / "y.cue", "y.wav", "Duo", "Singer & Guest")
    text = (src / "2 Duo" / "y.cue").read_text()  # a track that credits nobody has the album's credit
    (src / "2 Duo" / "y.cue").write_text(text.replace('    PERFORMER "Singer & Guest"\n', "", 1))
    image(src / "3 Loose" / "01 a.wav")
    before = snapshot(src)

    def credits():
        out = {}
        for p in (s.play_dir / "Discography").rglob("*.cue"):
            a = cue_of(p)[1]
            out[a["album"]["title"]] = a["album"]["performer"], {t["performer"] for t in a["files"][0]["tracks"]}
        return out

    def run(artist):
        c = db.open_db(s.app_db)
        play.queue(c, s, str(src), "me", artist)
        assert Worker(s, "w").run_once() == "done"
        row = c.execute("SELECT * FROM plays").fetchone()
        c.close()
        return row["album_artist"], json.loads(row["summary"])["notes"]

    as_credited = {"First": ("Band", {"Band"}), "Duo": ("Singer & Guest", {"Singer & Guest"})}
    together = {"First": ("The 'Band'", {"Band"}), "Duo": ("The 'Band'", {"Singer & Guest"})}
    assert run(None) == ("", []) and credits() == as_credited
    note = ["separate tracks, which keep the artist in their own tags: 1"]
    assert run(' The "Band"\n') == ("The 'Band'", note) and credits() == together
    assert run(None) == ("The 'Band'", note) and credits() == together  # a refresh keeps it
    assert run("") == ("", []) and credits() == as_credited
    assert snapshot(src) == before


def test_one_album_artist_keeps_same_titles_apart(s):
    src = s.downloads_dir / "Two"
    for d, who in (("1970 Live", "Band"), ("1980 Live", "Singer")):
        image(src / d / "x.wav")
        sheet(src / d / "x.cue", "x.wav", "Live", who)
    c = db.open_db(s.app_db)
    play.queue(c, s, str(src), "me", "Band")
    c.close()
    assert Worker(s, "w").run_once() == "done"
    titles = {cue_of(p)[1]["album"]["title"] for p in s.play_dir.rglob("*.cue")}
    assert len(titles) == 2 and all(t.startswith("Live [") for t in titles)


def test_the_marker_queues_once_and_does_not_undo_a_removal(s):
    a, b = s.downloads_dir / "Set" / "Marked", s.music_root / "Band"
    for d in (a, b):
        image(d / "01 a.wav")
        (d / play.MARKER).touch()
    image(s.downloads_dir / "Unmarked" / "01 a.wav")
    c = db.open_db(s.app_db)
    ensure_schedules(c, s)
    assert c.execute("SELECT enabled FROM schedules WHERE name = 'play'").fetchone()[0] == 1
    w = Worker(s, "w")
    while (state := w.run_once()) is not None:  # the schedule is due at once
        assert state == "done"
    assert {r["name"] for r in c.execute("SELECT name FROM plays")} == {os.path.join("Set", "Marked"), "Band"}
    c.execute("UPDATE plays SET state = 'removed' WHERE name = 'Band'")
    tasks.enqueue(c, play.MARKED)
    assert w.run_once() == "done"
    assert not c.execute("SELECT 1 FROM tasks WHERE state = 'queued'").fetchone()
    c.close()


def remove(s, target):
    """Plan the removal and run it; the plan task's state and the delete's row."""
    c = db.open_db(s.app_db)
    w = Worker(s, "w")
    tid = tasks.enqueue(c, "delete-plan", {"kind": play.REMOVE, "target": target})
    state = w.run_once()
    did = deletes.plan_task(c, tid)[1]
    return c, w, state, did


def test_take_out_deletes_links_only(s):
    src = s.downloads_dir / "Set" / "Rip"
    image(src / "a.wav")
    sheet(src / "a.cue", "a.wav")
    picture(src / "front.jpg")
    put(s, src)
    before = snapshot(src)
    c, w, state, did = remove(s, os.path.join("Set", "Rip"))
    assert state == "done"
    tasks.enqueue(c, "delete-run", {"delete": did})
    assert w.run_once() == "done"
    assert snapshot(src) == before
    assert list(s.play_dir.iterdir()) == []
    assert c.execute("SELECT state FROM plays").fetchone()[0] == "removed"
    c.close()


def test_the_last_copy_is_never_deleted(s):
    src = s.downloads_dir / "Rip"
    image(src / "a.wav")
    put(s, src)
    c, w, state, did = remove(s, "Rip")
    os.unlink(src / "a.wav")  # between the plan and the run
    tasks.enqueue(c, "delete-run", {"delete": did})
    assert w.run_once() == "stopped"
    assert (s.play_dir / "Rip" / "a.wav").is_file()
    c.close()
    c, _, state, did = remove(s, "Rip")
    assert state == "stopped" and did is None
    c.close()


def test_the_page_and_the_api(s):
    image(s.downloads_dir / "Rip" / "Disc" / "a.wav")
    app = TestClient(create_app(s))
    assert "Just play" in app.get("/play").text
    j = app.get("/api/v1/play").json()
    assert [(f["label"], f["there"], f["more"]) for f in j["folders"]] == [("Rip", False, True)]
    assert app.post("/api/v1/play", json={"source": "library"}).status_code == 422
    a = app.post("/api/v1/play", json={"source": "downloads/Rip"}).json()["task"]
    assert app.post("/api/v1/play", json={"source": "downloads/Rip"}).json()["task"] == a
    assert Worker(s, "w").run_once() == "done"
    j = app.get("/api/v1/play", params={"inside": "downloads/Rip"}).json()
    assert [(f["label"], f["there"]) for f in j["folders"]] == [("Disc", True)]
    page = app.get("/play").text
    assert 'data-out="Rip"' in page and "1 of 1 without" in page
    assert app.get("/play", params={"in": "../"}).status_code == 404
    named = app.post("/api/v1/play", json={"source": "downloads/Rip", "album_artist": "<Band>"}).json()["task"]
    assert app.post("/api/v1/play", json={"source": "downloads/Rip"}).json()["task"] != named
    assert Worker(s, "w").run_once() == Worker(s, "w").run_once() == "done"
    assert app.get("/api/v1/play").json()["there"][0]["album_artist"] == "<Band>"
    assert "<Band>" not in app.get("/play").text
    assert app.post("/api/v1/play", json={"source": "downloads/Rip", "album_artist": "x" * 201}).status_code == 422


def test_off_without_a_play_folder(settings):
    app = TestClient(create_app(settings))
    assert "YAMLO_PLAY_DIR" in app.get("/play").text
    assert app.post("/api/v1/play", json={"source": "x"}).status_code == 422


def test_a_wavpack_inside_a_disc_image_is_left_out(s):
    from test_wv_image import wv_blocks

    src = s.downloads_dir / "Rip"
    image(src / "CD1" / "disc.wav")
    sheet(src / "CD1" / "disc.cue", "disc.wav")
    (src / "CD2").mkdir()
    (src / "CD2" / "disc.iso.wv").write_bytes(b"\0" * 40000 + wv_blocks())
    state, _, summary = put(s, src)
    assert state == "done" and (summary["files"], summary["images"]) == (1, 1)
    assert [n for n in summary["notes"] if "CD2/disc.iso.wv: left out" in n]
    assert not list(s.play_dir.rglob("*.iso.wv"))
