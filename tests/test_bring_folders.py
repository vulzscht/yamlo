"""Downloads by artist: which folders an artist has, which of them the last
comparison covered, and which changed since; without reading a file."""

import json
import os
import re
import threading
import time
from html import unescape

import pytest
import test_bring
from fastapi.testclient import TestClient
from test_bring import compared, tune, work

from yamlo import bring, bring_folders, cli, db
from yamlo.web import create_app

s = test_bring.s  # the fixture: a music root with an artist, Band


def artist(s, *names):
    c = db.open_db(s.app_db)
    for n in names:
        c.execute("INSERT INTO artists (name, status, updated) VALUES (?, 'queued', 'x')", (n,))
    c.close()


def blocks(s) -> dict:
    """The page's data, as a fresh server has it."""
    return {b["artist"]: b for b in TestClient(create_app(s)).get("/api/v1/downloads").json()["by_artist"]}


def states(block) -> list[tuple]:
    return [(x["folder"], x["state"], x["releases"]) for x in block["folders"]]


def text(html: str) -> str:
    html = re.sub(r"<(script|style)\b.*?</\1>", "", html[html.index("<main>") :], flags=re.S)
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", html)))


def age(top, seconds=3600):
    """The folder as if nothing had happened in it for an hour."""
    then = time.time() - seconds
    for dp, _, _ in os.walk(top):
        os.utime(dp, (then, then))


def test_folders_stand_under_their_artist_and_say_what_was_compared(s):
    artist(s, "Quiet Trio", "Absent")
    for f in ("Band - One/A", "Band - One/B", "Band live/C", "Quiet Trio box/D", "Mystery tape/E", "Side job/F"):
        tune(s.downloads_dir / f / f"{f[-1]}.wav", 30)
    b = blocks(s)
    assert list(b) == ["Band", "Quiet Trio"]
    assert states(b["Band"]) == [("Band - One", "not compared", 0), ("Band live", "not compared", 0)]
    # one folder added by hand; two more turn up after the comparison
    app, _ = compared(s, also=["Side job"])
    tune(s.downloads_dir / "VA - Band" / "G" / "G.wav", 30)
    tune(s.downloads_dir / "Band, more" / "H" / "H.wav", 30)
    tune(s.downloads_dir / "Band live" / "I" / "I.wav", 30)
    b = blocks(s)
    assert states(b["Band"]) == [
        ("Band, more", "not compared", 0), ("VA - Band", "not compared", 0), ("Band live", "changed", 1),
        ("Band - One", "compared", 2), ("Side job", "compared", 1)]  # fmt: skip
    assert (b["Band"]["new"], b["Band"]["changed"], b["Band"]["also"]) == (2, 1, ["Side job"])
    page = TestClient(create_app(s)).get("/downloads").text
    said = text(page)
    assert "3 of 5 folders compared, 1 changed since" in said and "Compare with 2 new folders" in said
    assert re.search(r"4 releases · \d worth bringing in · 4 new tracks", said)
    assert re.search(r"Band - One compared \d{4}-\d\d-\d\d \d\d:\d\d UTC, 2 releases", said)
    assert "Band live changed since compared" in said and "VA - Band not compared yet" in said
    assert "Quiet Trio its only folder not compared yet Quiet Trio box not compared yet move to Various Artists" in said
    # a folder no artist has waits under Various Artists, with a field for one
    assert "Various Artists (1)" in said and page.count('<form data-folder="Mystery tape">') == 1
    # the same lines on the artist's own page; only folders not listed there are offered to add
    page = TestClient(create_app(s)).get("/downloads/Band").text
    assert "3 of 5 folders compared, 1 changed since" in text(page) and "VA - Band not compared yet" in text(page)
    assert re.findall(r"<option>(.*?)</option>", page) == ["Mystery tape", "Quiet Trio box"]
    # the button of the block takes them all, those by hand too
    r = app.post("/api/v1/downloads/Band/compare", json={"also": b["Band"]["also"]})
    assert r.status_code == 200 and "being compared now" in text(app.get("/downloads").text)
    assert work(s) == ["done"]
    b = blocks(s)
    assert list(b) == ["Quiet Trio", "Band"]  # nothing left to do: after those with something
    assert {x["state"] for x in b["Band"]["folders"]} == {"compared"} and len(b["Band"]["folders"]) == 5
    said = text(TestClient(create_app(s)).get("/downloads").text)
    assert "all 5 folders compared" in said and "Compare again" in said


def test_an_unmatched_folder_moves_to_the_artist_it_was_compared_under(s):
    for f in ("Mystery tape", "Oddity"):
        tune(s.downloads_dir / f / "A" / "Alpha.wav", 30)
    app = TestClient(create_app(s))
    assert app.get("/api/v1/downloads").json()["no_artist"] == ["Mystery tape", "Oddity"]
    # by hand, under an artist nobody knew
    assert app.post("/api/v1/downloads/New Name/compare", json={"also": ["Mystery tape"]}).status_code == 200
    j = app.get("/api/v1/downloads").json()
    assert j["no_artist"] == ["Oddity"] and states(j["by_artist"][0]) == [("Mystery tape", "not compared", 0)]
    assert work(s) == ["done"]
    b = blocks(s)["New Name"]
    assert states(b) == [("Mystery tape", "compared", 1)] and b["also"] == ["Mystery tape"]
    # from now on its name counts too, and what was added by hand stays
    tune(s.downloads_dir / "new name live" / "B" / "Beta.wav", 30)
    assert blocks(s)["New Name"]["new"] == 1
    r = compared(s, "New Name")[1]
    assert r["also"] == ["Mystery tape"] and r["result"]["tops"] == ["Mystery tape", "new name live"]
    # a folder that is gone is not listed, the comparison is
    for f in ("Mystery tape", "new name live"):
        os.rename(s.downloads_dir / f, s.work_dir / f)
    assert blocks(s)["New Name"]["folders"] == [] and "no folder in the downloads now" in app.get("/downloads").text


def test_a_folder_found_by_its_files_is_kept_by_the_button(s):
    tune(s.downloads_dir / "Else" / "A" / "Alpha.wav", 30)
    tune(s.music_root / "Band" / "Old" / "Alpha.wav", 30)
    assert compared(s)[1]["result"]["tops"] == ["Else"]
    b = blocks(s)["Band"]
    assert states(b) == [("Else", "compared", 1)] and b["also"] == ["Else"]


def test_only_what_comes_or_goes_in_the_downloads_is_a_change(s):
    down = s.downloads_dir / "Band"
    tune(down / "One" / "CD1" / "Alpha.wav", 30)
    tune(down / "Two" / "Beta.wav", 40)
    age(down)
    app, r = compared(s)
    was = bring.stamp(str(down))
    assert r["result"]["stamps"] == {"Band": was} and was["dirs"] == 4
    # hard links out of it change nothing in it
    assert app.post("/api/v1/downloads/Band/bring", json={"bring": ["Band/One", "Band/Two"]}).status_code == 200
    assert work(s, 1) == ["done"]
    assert os.stat(down / "Two" / "Beta.wav").st_nlink == 2 and bring.stamp(str(down)) == was
    assert blocks(s)["Band"]["changed"] == 0
    assert work(s) == ["done"] and blocks(s)["Band"]["changed"] == 0
    # deep down, a file more; then the same with an old date on the folder that came
    tune(down / "One" / "CD1" / "Bonus.wav", 9)
    assert states(blocks(s)["Band"]) == [("Band", "changed", 2)]
    compared(s)
    tune(s.work_dir / "moved" / "Gamma.wav", 9)
    age(s.work_dir / "moved")
    os.rename(s.work_dir / "moved", down / "Three")
    assert blocks(s)["Band"]["changed"] == 1
    compared(s)
    os.unlink(down / "Two" / "Beta.wav")
    assert blocks(s)["Band"]["changed"] == 1


def test_a_comparison_without_stamps_goes_by_its_time(s):
    down = s.downloads_dir / "Band"
    tune(down / "One" / "Alpha.wav", 30)
    age(down)
    r = compared(s)[1]["result"]
    del r["stamps"]
    c = db.open_db(s.app_db)
    c.execute("UPDATE brings SET result = ?, updated = ?", (json.dumps(r), "2001-02-03T04:05:06+00:00"))
    assert blocks(s)["Band"]["changed"] == 1
    c.execute("UPDATE brings SET updated = ?", (db.now(),))
    c.close()
    assert states(blocks(s)["Band"]) == [("Band", "compared", 1)]


def test_a_slow_disk_does_not_hold_up_the_page(s, monkeypatch):
    tune(s.downloads_dir / "Band" / "One" / "Alpha.wav", 30)
    compared(s)
    real, go, walks = bring.stamp, threading.Event(), []

    def slow(path):
        walks.append(path)
        go.wait(20)
        return real(path)

    monkeypatch.setattr(bring, "stamp", slow)
    monkeypatch.setattr(bring_folders, "BUDGET", 0.05)
    app = TestClient(create_app(s))
    for _ in range(2):
        assert "not checked for changes yet" in app.get("/downloads").text
    assert len(walks) == 1  # the second load waited for the walk of the first
    go.set()
    for _ in range(100):
        if states(app.get("/api/v1/downloads").json()["by_artist"][0]) == [("Band", "compared", 1)]:
            break
        time.sleep(0.02)
    else:
        raise AssertionError("the walk behind the page was lost")


def test_a_stamp_is_kept_for_a_while_but_not_past_a_comparison(tmp_path):
    (tmp_path / "a").mkdir()
    path, stamps = str(tmp_path / "a"), bring_folders.Stamps()
    first = stamps.get({path: 0.0})
    assert first == {path: {"mtime": os.stat(path).st_mtime_ns, "dirs": 1}}
    (tmp_path / "a" / "b").mkdir()
    assert stamps.get({path: 0.0}) == first
    # a comparison ended just now: what was taken before it says nothing
    assert stamps.get({path: float(int(time.time()))})[path]["dirs"] == 2
    assert stamps.get({str(tmp_path / "gone"): 0.0}) == {str(tmp_path / "gone"): None}


@pytest.mark.parametrize(
    ("new", "changed", "n", "updated", "said", "button"),
    [
        (0, 0, 5, "x", "all 5 folders compared", "Compare again"),
        (2, 0, 5, "x", "3 of 5 folders compared", "Compare with 2 new folders"),
        (1, 1, 3, "x", "2 of 3 folders compared, 1 changed since", "Compare with 1 new folder"),
        (2, 0, 2, "", "0 of 2 folders compared", "Compare"),
        (0, 0, 1, "x", "its only folder compared", "Compare again"),
        (1, 0, 1, "", "its only folder not compared yet", "Compare"),
    ],
)
def test_the_words_of_a_block(new, changed, n, updated, said, button):
    from yamlo.bring_web import TEMPLATES

    m = TEMPLATES.get_template("_folders.html").module
    b = {"new": new, "changed": changed, "folders": [{}] * n, "updated": updated}
    assert (str(m.covered(b)).strip(), str(m.label(b)).strip()) == (said, button)


def test_only_known_artists_get_a_block(s, monkeypatch):
    monkeypatch.setattr(cli, "load", lambda: s)
    artist(s, "Classics", "REM", "The Quiet Trio", "Band (2)")
    folders = ("Band - Original Classics", "Tournament Rematch", "R.E.M. - Live", "Quiet Trio1.AAC", "VA - Classics",
               "Newcomer & Sons [FLAC]", "The Newcomer and Sons 2")  # fmt: skip
    for f in folders:
        (s.downloads_dir / f).mkdir(parents=True)

    def shown():
        j = TestClient(create_app(s)).get("/api/v1/downloads").json()
        return {b["artist"]: [x["folder"] for x in b["folders"]] for b in j["by_artist"]}, j["no_artist"]

    # no list: all of the queue; the name at the start wins over a longer one further on
    by, rest = shown()
    assert by["Classics"] == ["VA - Classics"] and by["REM"] == ["R.E.M. - Live"] and "Tournament Rematch" in rest
    names = s.data_dir / "known.txt"
    names.parent.mkdir(exist_ok=True)
    names.write_text("Band\nR.E.M.\n\nThe Quiet Trio\nNewcomer and Sons\nElsewhere\n", encoding="utf-8")
    assert cli.main(["known-artists", str(names)]) == 0
    by, rest = shown()
    assert by == {"Band": ["Band - Original Classics"], "REM": ["R.E.M. - Live"],
                  "Newcomer and Sons": ["Newcomer & Sons [FLAC]", "The Newcomer and Sons 2"]}  # fmt: skip
    assert rest == ["Quiet Trio1.AAC", "Tournament Rematch", "VA - Classics"]
    # an empty file is a mistake, not an empty list
    names.write_text("\n", encoding="utf-8")
    assert cli.main(["known-artists", str(names)]) == 1 and shown() == (by, rest)
    # compared by hand counts
    assert TestClient(create_app(s)).post("/api/v1/downloads/Classics/compare", json={}).status_code == 200
    assert shown()[0]["Classics"] == ["VA - Classics"]


def test_a_name_in_a_folders_name_is_whole_words():
    for folder, artist, how in (
        ("Tournament Rematch", "REM", 0), ("R.E.M. - Live", "REM", 2), ("Dream1.AAC", "Dream", 2),
        ("Dreamers", "Dream", 0),
        ("Name_-_Album_[2011]", "Name", 2), ("Live - Сектор", "СЕКТОР", 1), ("The Name", "Name", 2), ("Album", "", 0),
        ("One Name Can Lead", "Name", 0), ("The Best of Name", "Name", 0), ("VA - Name - Album", "Name", 1),
        ("V.A. -2002- Name", "Name", 1), ("1992 Name live", "Name", 1), ("VA-Name-Album-2001", "Name", 1),
        ("Semi-Name of it", "Name", 0), ("Other, Name", "Name", 1), ("Songs–Name", "Name", 1),
        ("Björk - Post", "Bjork", 2), ("B-52's", "B52s", 2), ("Ghosts and Co", "Ghosts & Co", 2)):  # fmt: skip
        assert bring.holds(folder, artist) == how, (folder, artist)
