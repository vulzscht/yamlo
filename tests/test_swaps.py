"""Split albums whose disc image lies in the downloads: which are found, and
that the image is in and checked before a track goes."""

import json
import os
import shutil
import subprocess
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient
from test_pipeline import needs_tools, settings_for
from test_play import image, picture, sheet

from yamlo import db, deletes, swaps, tasks
from yamlo.normalise.cue import parse_cue_text
from yamlo.normalise.pcm import range_md5s
from yamlo.web import create_app
from yamlo.wholes import file as filing
from yamlo.wholes import store
from yamlo.worker import Worker

pytestmark = needs_tools
RID = "11111111-1111-4111-8111-111111111111"
CUTS = (10, 235, 460)  # the cue sheet's marks (test_play.sheet), in frames
BYTES = 44100 * 4 // 75
RAW = ("flac -s -f --force-raw-format --endian=little --sign=signed --channels=2 --bps=16"
       " --sample-rate=44100").split()  # fmt: skip


@pytest.fixture
def s(tmp_path):
    down = tmp_path / "music" / "downloads"
    down.mkdir(parents=True)
    return replace(settings_for(tmp_path, downloads_dir=down, library_dir=tmp_path / "music" / "library",
                                inbox_dir=tmp_path / "music" / "inbox"),
                   beets_library=tmp_path / "beets.db", beets_config_dir=tmp_path)  # fmt: skip


def library(s):
    from beets.library import Library

    return Library(str(s.beets_library), str(s.library_dir))


def rip(s, name, **kw):
    folder = s.downloads_dir / name
    image(folder / "disc.wav")
    sheet(folder / "disc.cue", "disc.wav", **kw)
    return folder / "disc.wav"


def cut(s, folder, sources, cuts=CUTS, number="ABC-12345", mbid=RID, pregap=True):
    """An album of the library: FLAC tracks cut from each of these images."""
    from beets.library import Item

    items, at = [], s.library_dir / "The Band" / folder
    for disc, src in enumerate(sources, 1):
        pcm = src.read_bytes()[44:]
        ends = [*[c * BYTES for c in cuts[1:]], len(pcm)]
        for n, (a, b) in enumerate(zip([0 if pregap else cuts[0] * BYTES, *[c * BYTES for c in cuts[1:]]], ends,
                                       strict=True), 1):  # fmt: skip
            p = at / f"{disc}-{n:02d} Song {n}.flac"
            p.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run([*RAW, "-o", str(p), "-"], input=pcm[a:b], check=True)
            i = Item.from_path(os.fsencode(str(p)))
            i.update({"title": f"Song {n}", "artist": "Guest" if n == 2 else "The Band", "albumartist": "The Band",
                      "album": "Real Title", "disc": disc, "track": n, "mb_albumid": mbid, "catalognum": number,
                      "year": 1998, "original_year": 1975, "mb_trackid": f"r{n}", "media": "CD"})  # fmt: skip
            items.append(i)
    picture(at / "cover.jpg", color="blue")
    picture(at / "artwork" / "back.jpg")
    (at / "rip").mkdir()
    (at / "rip" / "old.log").write_text("log")
    return library(s).add_album(items).id


def look(s):
    c, w = db.open_db(s.app_db), Worker(s, "w")
    tasks.enqueue(c, swaps.LOOK)
    assert w.run_once() == "done"
    return c, w, {r["id"]: r for r in swaps.listing(c)}


def planned(c, w, album):
    swaps.queue_plans(c, [album], "me")
    assert w.run_once() == "done"
    row = c.execute("SELECT * FROM deletes ORDER BY id DESC LIMIT 1").fetchone()
    return row["id"], json.loads(row["plan"])


def go(c, w, did):
    tasks.enqueue(c, "delete-run", {"delete": did}, who="me")
    return w.run_once()


def test_the_sums_of_a_stream_are_those_of_its_ranges(s):
    import hashlib

    src = rip(s, "A")
    pcm = src.read_bytes()[44:]
    at = [c * BYTES for c in CUTS]
    want = [hashlib.md5(pcm[a:b]).hexdigest() for a, b in zip(at, [*at[1:], None], strict=True)]
    assert range_md5s(str(src), list(CUTS)) == (16, want, hashlib.md5(pcm[: at[1]]).hexdigest())
    with pytest.raises(RuntimeError):
        range_md5s(str(src), [0, 75 * 60])


def test_what_fits_is_found_and_lengths_alone_are_not_enough(s):
    same, other = rip(s, "Same"), rip(s, "Another rip [ABC 12345]")
    exact = cut(s, "1975 - Real Title", [same])
    short = cut(s, "No pregap", [same], mbid="", pregap=False)
    number = cut(s, "Number", [other, same], mbid="")  # one disc to the bit, one by the number
    shutil.copy(rip(s, "third"), s.downloads_dir.parent / "third.wav")
    shutil.rmtree(s.downloads_dir / "third")
    image(other)  # the same lengths, other sound
    pressing = cut(s, "Pressing", [s.downloads_dir.parent / "third.wav"], number="XYZ-99999", mbid="")
    before = {p: (p.stat().st_ino, p.read_bytes()) for p in s.downloads_dir.rglob("*") if p.is_file()}
    c, w, found = look(s)
    assert {a: r["same"] for a, r in found.items()} == {exact: "sound", short: "sound", number: "number"}
    assert pressing not in found
    assert found[number]["images"] == ["Another rip [ABC 12345]/disc.wav", "Same/disc.wav"]
    assert before == {p: (p.stat().st_ino, p.read_bytes()) for p in s.downloads_dir.rglob("*") if p.is_file()}
    # again: nothing is read or decoded a second time
    swaps_read, swaps._read = swaps._read, None
    sums, swaps.range_md5s = swaps.range_md5s, None
    try:
        assert {a: r["same"] for a, r in look(s)[2].items()} == {a: r["same"] for a, r in found.items()}
    finally:
        swaps._read, swaps.range_md5s = swaps_read, sums


def test_the_image_takes_the_place_of_the_tracks(s):
    src = [rip(s, "Box/a"), rip(s, "Box/b")]
    (s.downloads_dir / "Box" / "a" / "disc.log").write_text("the rip")
    album = cut(s, "1975 - Real Title", src)
    c, w, _ = look(s)
    did, plan = planned(c, w, album)
    assert plan["same"] == "sound" and len(plan["files"]) == 9 and "to the bit" in plan["checks"][0]
    assert swaps.listing(c)[0]["delete"] == did and not swaps.queue_plans(c, [album], "me")
    old = s.library_dir / "The Band" / "1975 - Real Title"
    assert len(list(old.glob("*.flac"))) == 6  # a plan changes nothing
    assert go(c, w, did) == "done"
    # the same folder, now with the images: the links they are in the downloads
    assert sorted(os.listdir(old)) == ["CD1.cue", "CD1.wav", "CD2.cue", "CD2.wav", "artwork", "cover.jpg", "rip"]
    assert os.path.samefile(old / "CD1.wav", src[0]) and os.path.samefile(old / "CD2.wav", src[1])
    assert src[0].exists() and (s.downloads_dir / "Box" / "a" / "disc.cue").exists()
    a = store.all_there(c)[0]
    assert (a["release_id"], a["year"], a["album"], a["folder"]) == (RID, 1975, "Real Title", str(old))
    assert a["info"]["catno"] == "ABC-12345" and not filing.verify(a)
    got = parse_cue_text((old / "CD2.cue").read_text())["files"][0]
    assert [(t["title"], t["performer"], t["idx"][1]) for t in got["tracks"]] == [
        ("Song 1", "The Band", 10), ("Song 2", "Guest", 235), ("Song 3", "The Band", 460)]  # fmt: skip
    from PIL import Image

    assert Image.open(old / "cover.jpg").getpixel((5, 5))[2] > 200  # the album's own cover, not the rip's
    assert (old / "artwork" / "back.jpg").exists() and (old / "rip" / "old.log").exists()
    assert [p.read_text() for p in (old / "rip").rglob("disc.log")] == ["the rip"]
    assert library(s).get_album(album) is None and not swaps.listing(c)
    assert not any(p.is_file() for p in s.inbox_dir.rglob("*"))
    assert json.loads(deletes.get(c, did)["result"])["files"] == 9
    assert not look(s)[2]


def test_nothing_goes_when_something_changed(s, monkeypatch):
    src = rip(s, "A")
    album = cut(s, "1975 - Real Title", [src])
    old = s.library_dir / "The Band" / "1975 - Real Title"
    c, w, _ = look(s)
    did, _ = planned(c, w, album)
    (old / "new.txt").write_text("x")
    assert go(c, w, did) == "stopped" and len(list(old.glob("*.flac"))) == 3
    (old / "new.txt").unlink()
    did, _ = planned(c, w, album)
    monkeypatch.setattr(filing, "verify", lambda a, audio=True: ["CD1.wav: other audio"])
    assert go(c, w, did) == "stopped" and len(list(old.glob("*.flac"))) == 3
    assert "other audio" in json.loads(deletes.get(c, did)["result"])["note"]
    monkeypatch.undo()
    # the image is in already: a later look keeps the album, the next plan files nothing twice
    assert list(look(s)[2]) == [album]
    did, _ = planned(c, w, album)
    assert go(c, w, did) == "done"
    assert len(store.all_there(c)) == 1 and sorted(p.name for p in old.glob("*.*")) == [
        "Real Title.cue", "Real Title.wav", "cover.jpg"]  # fmt: skip


def test_an_image_that_changed_is_looked_at_again(s):
    src = rip(s, "A")
    album = cut(s, "1975 - Real Title", [src])
    c, w, _ = look(s)
    did, _ = planned(c, w, album)
    image(src)
    assert go(c, w, did) == "stopped"
    assert len(list((s.library_dir / "The Band" / "1975 - Real Title").glob("*.flac"))) == 3
    assert not store.all_there(c) and not look(s)[2]


def test_the_page_and_its_api(s):
    album = cut(s, "1975 - Real Title", [rip(s, "A")])
    web = TestClient(create_app(s), headers={"x-authentik-username": "alice"})
    assert "Not looked yet" in web.get("/swaps").text and 'href="/swaps"' in web.get("/downloads").text
    t = web.post("/api/v1/swaps/look", json={}).json()["task"]
    assert web.post("/api/v1/swaps/look", json={}).json()["task"] == t
    w = Worker(s, "w")
    assert w.run_once() == "done"
    page = web.get("/swaps").text
    assert "The same sound (1, " in page and "A/disc.wav" in page and "Another rip" not in page.split("<script>")[0]
    assert web.post("/api/v1/swaps/plan", json={"albums": [album + 1]}).status_code == 404
    assert len(web.post("/api/v1/swaps/plan", json={"albums": [album]}).json()["tasks"]) == 1
    assert web.get("/api/v1/swaps").json()["albums"][0]["planning"]
    assert w.run_once() == "done"
    assert "/deletes#delete-1" in web.get("/swaps").text
