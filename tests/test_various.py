"""Collections: a section of their own on the Downloads page, and a comparison
that looks for their albums in the whole library."""

import os
import re
import sqlite3
from dataclasses import replace

import pytest
import test_bring
from fastapi.testclient import TestClient
from test_bring import tune, work
from test_bring_folders import artist, states, text

from yamlo import various
from yamlo.web import create_app

s = test_bring.s  # the fixture: a music root with an artist, Band


@pytest.mark.parametrize(
    "folder, name",
    [
        ("VA - 1995 - Two Things [10 CD]", "Two Things"), ("V.A. - Show Time (2014) [2CD]", "Show Time"),
        ("Various Artists-Some Film (2012) [ALAC]", "Some Film"), ("(OST) Some Show [Lossless]", "Some Show"),
        ("Some_Show_TV_OST", "Some Show TV"), ("Some Show - Original Soundtrack", "Some Show"),
        ("2007 - The 4400", "The 4400"), ("101 Songs", "101 Songs"), ("Valley OST", "Valley"), ("[OST]", "[OST]"),
        ("Various", "Various"),
    ],
)  # fmt: skip
def test_a_collection_is_called_after_its_folder(folder, name):
    assert various.name_of(folder) == name


def test_collections_have_a_section_of_their_own(s):
    artist(s, "Kin", "Some Show")
    for f in ("Kin - Live", "One Kin Can Lead to Another [FLAC]", "Some Film OST", "VA - Some Show"):
        tune(s.downloads_dir / f / "A" / "Alpha.wav", 30)
    app = TestClient(create_app(s))
    j = app.get("/api/v1/downloads").json()
    assert {b["artist"]: [x["folder"] for x in b["folders"]] for b in j["by_artist"]} == {
        "Kin": ["Kin - Live"], "Some Show": ["VA - Some Show"]}  # fmt: skip
    assert j["names"] == {"One Kin Can Lead to Another [FLAC]": "One Kin Can Lead to Another",
                          "Some Film OST": "Some Film"}  # fmt: skip
    page = app.get("/downloads").text
    assert "Artists (2)" in text(page) and "Various Artists (2)" in text(page)
    assert page.count('data-collection="Some Film" data-folder="Some Film OST"') == 1
    # compared as a collection, it gets a block there
    r = app.post("/api/v1/downloads/Some Film/compare", json={"also": ["Some Film OST"], "various": True})
    assert r.status_code == 200 and work(s) == ["done"]
    b = {b["artist"]: b for b in app.get("/api/v1/downloads").json()["by_artist"]}
    assert b["Some Film"]["various"] and not b["Kin"]["various"]
    assert states(b["Some Film"]) == [("Some Film OST", "compared", 1)]
    said = text(app.get("/downloads").text)
    assert "Artists (2)" in said and re.search(r"Various Artists \(2\).*Some Film its only folder compared", said)
    assert "held against the whole library" in text(app.get("/downloads/Some Film").text)
    # a block moves there and back
    for on in (True, False):
        assert app.post("/api/v1/downloads/Some Show/various", json={"various": on}).json() == {"various": on}
        b = {b["artist"]: b for b in app.get("/api/v1/downloads").json()["by_artist"]}
        assert b["Some Show"]["various"] is on
        assert ("Various Artists (3)" in text(app.get("/downloads").text)) is on
    # a folder called like an artist keeps its full name, or it would land there
    os.makedirs(s.downloads_dir / "Kin2" / "x")
    os.makedirs(s.downloads_dir / "OST" / "x")
    assert app.get("/api/v1/downloads").json()["names"]["OST"] == "OST"


def test_a_folder_given_to_another_leaves_the_artist_it_is_named_after(s):
    for f in ("Band", "Band OST"):
        tune(s.downloads_dir / f / "A" / "Alpha.wav", 30)
    app = TestClient(create_app(s))
    r = app.post("/api/v1/downloads/Band (show)/compare", json={"also": ["Band OST"], "various": True})
    assert r.status_code == 200
    b = {b["artist"]: [x["folder"] for x in b["folders"]] for b in app.get("/api/v1/downloads").json()["by_artist"]}
    assert b == {"Band": ["Band"], "Band (show)": ["Band OST"]}


def disc(top, lengths, names):
    for n, (sec, name) in enumerate(zip(lengths, names, strict=True), 1):
        tune(top / f"{n:02d} - {name}.wav", sec, n)


def library(s, tmp_path, albums) -> object:
    """A beets library of albums: folder to (title, seconds, disc)."""
    lib, n = tmp_path / "beets.db", 0
    c = sqlite3.connect(lib)
    c.execute("CREATE TABLE items (album_id INTEGER, disc INTEGER, track INTEGER, title TEXT, length REAL, path BLOB,"
              " albumartist TEXT, artist TEXT, format TEXT)")  # fmt: skip
    for a, (folder, tracks) in enumerate(albums.items()):
        for i, (title, sec, d) in enumerate(tracks, 1):
            n += 1
            rel = f"{folder}/{d}-{i:02d}.wav"
            tune(s.library_dir / rel, sec, 40 + n)
            c.execute("INSERT INTO items VALUES (?, ?, ?, ?, ?, ?, 'Somebody', 'x', 'WAV')",
                      (a, d, i, title, sec, os.fsencode(rel)))  # fmt: skip
    c.commit()
    c.close()
    return replace(s, beets_library=lib)


def test_a_collection_is_looked_for_in_the_whole_library(s, tmp_path):
    w = "abcdefghijklmnop"
    down = s.downloads_dir / "VA - Show"
    one, two, song = [20, 31, 25, 40, 33, 28, 51], [22, 35, 27], [30, 44, 38, 26]
    disc(down / "Score", one, [f"Theme {x}" for x in w[:7]])  # there, in another script, with a track more
    disc(down / "Single", two, ["Opening", "Ending", "Opening (TV)"])  # there, by its lengths alone
    disc(down / "Near", [23, 36, 28], ["Uno", "Due", "Tre"])  # a second off everywhere: another one
    disc(down / "Songs", song, ["Alpha", "Beta", "Gamma", "Delta"])  # there by its titles
    disc(down / "Mix", [30, 60, 70, 80], ["Alpha", "New", "Newer", "Newest"])  # one song of it is
    s = library(s, tmp_path, {
        "Composer/Score": [(f"曲{i}", x, 1) for i, x in enumerate(one)] + [("おまけ", 77, 1)]
        + [(f"二{i}", 90 + 7 * i, 2) for i in range(9)],
        "Singer/Single": [(f"歌{i}", x + 0.3, 1) for i, x in enumerate(two)],
        "Other/Songs": [(t, x + 2, 1) for t, x in zip(["Alpha", "Beta", "Gamma", "Delta"], song, strict=True)],
    })  # fmt: skip
    app = TestClient(create_app(s))
    assert app.post("/api/v1/downloads/Show/compare", json={"also": ["VA - Show"], "various": True}).status_code == 200
    assert work(s) == ["done"]
    r = {x["folder"].split("/")[-1]: x for x in app.get("/api/v1/downloads/Show").json()["result"]["new"]}
    assert {n: (x["library"], len(x["fresh"])) for n, x in r.items()} == {
        "Score": (7, 0), "Single": (3, 0), "Near": (0, 3), "Songs": (4, 0), "Mix": (1, 3)}  # fmt: skip
    assert {n for n, x in r.items() if x["pick"]} == {"Near", "Mix"}
    # as an artist it has nothing there
    assert app.post("/api/v1/downloads/Show/various", json={"various": False}).status_code == 200
    app.post("/api/v1/downloads/Show/compare", json={})
    assert work(s) == ["done"]
    assert not any(x["library"] for x in app.get("/api/v1/downloads/Show").json()["result"]["new"])
