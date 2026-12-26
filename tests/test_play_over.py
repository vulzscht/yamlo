"""The split copies of albums that play from their disc images: which albums
of the library go, which stay, and that nothing goes when something changed."""

import json
import os
import wave
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from yamlo import db, deletes, play, play_over, tasks
from yamlo.web import create_app
from yamlo.worker import Worker

NAMES = ("One", "Two", "Three", "Four")


def wav(path, seconds):
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(os.urandom(int(16000 * seconds)))


def disc(folder, title, lengths, names=NAMES):
    """A disc image with its cue."""
    wav(folder / "disc.wav", sum(lengths))
    text, at = f'PERFORMER "Band"\nTITLE "{title}"\nFILE "disc.wav" WAVE\n', 0
    for n, (name, s) in enumerate(zip(names, lengths, strict=False), 1):
        text += f'  TRACK {n:02d} AUDIO\n    TITLE "{name}"\n    INDEX 01 {at // 60:02d}:{at % 60:02d}:00\n'
        at += s
    (folder / "disc.cue").write_text(text)


@pytest.fixture
def s(settings, tmp_path):
    root = tmp_path / "music"
    for d in ("downloads", "library", "_play"):
        (root / d).mkdir(parents=True)
    return replace(settings, music_root=root, downloads_dir=root / "downloads", library_dir=root / "library",
                   play_dir=root / "_play", work_dir=root / "_work", beets_library=tmp_path / "beets.db",
                   beets_config_dir=tmp_path, min_free_bytes=0)  # fmt: skip


def library(s):
    from beets.library import Library

    return Library(str(s.beets_library), str(s.library_dir))


def album(s, folder, discs, names=NAMES, bits=16, artist="Band"):
    """A split album in the library: a list of the tracks' lengths per disc.
    beets' own lengths are another source's: a little off."""
    from beets.library import Item

    items = []
    for d, lengths in enumerate(discs, 1):
        for n, (seconds, name) in enumerate(zip(lengths, names, strict=False), 1):
            p = s.library_dir / artist / folder / f"{d}-{n:02d} {name}.wav"
            wav(p, seconds)
            items.append(Item(path=os.fsencode(str(p)), length=seconds + 0.9, bitdepth=bits, samplerate=8000,
                              title=name, track=n, disc=d, albumartist=artist, album=folder))  # fmt: skip
    (s.library_dir / artist / folder / "cover.jpg").write_bytes(b"jpg")
    return library(s).add_album(items).id


def put(s, name="Set"):
    c = db.open_db(s.app_db)
    play.queue(c, s, str(s.downloads_dir / name), "me")
    w = Worker(s, "w")
    assert w.run_once() == "done"
    return c, w


def planned(c, w, target="Set"):
    tid = tasks.enqueue(c, "delete-plan", {"kind": play_over.KIND, "target": target})
    state = w.run_once()
    did = deletes.plan_task(c, tid)[1]
    return state, did, json.loads(deletes.get(c, did)["plan"]) if did else {}


def test_same_discs_go_and_the_rest_stays(s):
    disc(s.downloads_dir / "Set" / "A (1990)", "A", (4, 6, 5, 7))
    disc(s.downloads_dir / "Set" / "B" / "CD1", "B", (5, 5, 6, 6))
    disc(s.downloads_dir / "Set" / "B" / "CD2", "B", (6, 7, 4, 4))
    disc(s.downloads_dir / "Set" / "Single", "Single", (5, 6), ("Side", "Other"))
    goes = {
        album(s, "A", [(4.0, 6.4, 5.0, 6.8)]),  # another rip: not the same to the sample
        album(s, "B", [(5, 5, 6, 6), (6, 7, 4, 4)]),
        album(s, "Single", [(5, 6)], ("Side", "Other")),
    }
    stays = {
        album(s, "A longer", [(4, 6, 5, 9)]),
        album(s, "A in 24 bits", [(4, 6, 5, 7)], bits=24),
        album(s, "B with a third disc", [(5, 5, 6, 6), (6, 7, 4, 4), (9, 9, 9, 9)]),
        album(s, "Two other songs", [(5, 6)], ("Not", "These")),
        album(s, "Else", [(9, 9, 9)], artist="Someone"),
    }
    c, w = put(s)
    state, did, plan = planned(c, w)
    assert state == "done" and {r["album_id"] for r in plan["rows"]} == goes
    said = "\n".join(plan["checks"])
    assert "Band - A (A): plays from Set/A (1990)" in said and "Band - B (B): plays from Set/B\n" in said + "\n"
    assert said.count("stays: ") == 4 and "Someone" not in said
    tasks.enqueue(c, "delete-run", {"delete": did})
    assert w.run_once() == "done"
    lib = library(s)
    assert {a.id for a in lib.albums()} == stays
    assert len(list(lib.items())) == 4 + 4 + 12 + 2 + 3  # no track left without its album
    assert sorted(os.listdir(s.library_dir / "Band")) == ["A in 24 bits", "A longer", "B with a third disc",
                                                          "Two other songs"]  # fmt: skip
    assert (s.downloads_dir / "Set" / "A (1990)" / "disc.wav").is_file()
    assert (s.play_dir / "Set" / "A (1990)" / "disc.wav").is_file()
    c.close()


def test_a_first_track_ripped_without_its_pregap(s):
    disc(s.downloads_dir / "Set" / "A", "A", (6, 5, 5, 5))
    cue = s.downloads_dir / "Set" / "A" / "disc.cue"
    cue.write_text(cue.read_text().replace("INDEX 01 00:00:00", "INDEX 01 00:02:00", 1))
    gone = album(s, "A", [(4, 5, 5, 5)])
    c, w = put(s)
    assert [r["album_id"] for r in planned(c, w)[2]["rows"]] == [gone]
    c.close()


def test_of_several_pressings_the_one_it_was_made_from_is_named(s):
    for folder, lengths in (("A (X-1111)", (4, 6, 5, 7)), ("A (X-2222)", (4, 6, 5, 7)), ("A (X-3333)", (4, 6, 5, 8))):
        disc(s.downloads_dir / "Set" / folder, "A", lengths)
    near = album(s, "Near", [(4, 6, 5, 7.9)])
    numbered = album(s, "Numbered", [(4.2, 6, 5, 7.6)])
    lib = library(s)
    a = lib.get_album(numbered)
    a["catalognum"] = "X 2222"
    a.store()
    c, w = put(s)
    plan = planned(c, w)[2]
    assert [r["album_id"] for r in plan["rows"]] == [near, numbered]
    assert [x.rsplit(" ", 1)[1] for x in plan["checks"] if "plays from" in x] == ["(X-3333)", "(X-2222)"]
    c.close()


def test_marks_set_elsewhere_on_the_same_disc(s):
    disc(s.downloads_dir / "Set" / "A", "A", (4, 6, 5, 7))
    same = album(s, "A", [(7, 3, 5, 7)])
    album(s, "Another", [(7, 3, 5, 7.5)])
    c, w = put(s)
    assert [r["album_id"] for r in planned(c, w)[2]["rows"]] == [same]
    c.close()


def test_a_folder_with_another_file_stays(s):
    disc(s.downloads_dir / "Set" / "A", "A", (4, 6, 5, 7))
    album(s, "A", [(4, 6, 5, 7)])
    wav(s.library_dir / "Band" / "A" / "bonus.wav", 0.1)
    c, w = put(s)
    _, did, plan = planned(c, w)
    assert deletes.get(c, did)["state"] == "nothing" and "does not hold exactly its files" in plan["checks"][0]
    c.close()


@pytest.mark.parametrize("change", ["image", "new file"])
def test_nothing_goes_when_something_changed(s, change):
    disc(s.downloads_dir / "Set" / "A", "A", (4, 6, 5, 7))
    album(s, "A", [(4, 6, 5, 7)])
    c, w = put(s)
    _, did, _ = planned(c, w)
    if change == "image":
        os.unlink(s.play_dir / "Set" / "A" / "disc.wav")
    else:
        (s.library_dir / "Band" / "A" / "notes.txt").write_text("mine")
    before = sorted(s.library_dir.rglob("*"))
    tasks.enqueue(c, "delete-run", {"delete": did})
    assert w.run_once() == "stopped"
    assert sorted(s.library_dir.rglob("*")) == before and len(list(library(s).albums())) == 1
    c.close()


def test_only_a_folder_that_is_there_and_the_button(s):
    disc(s.downloads_dir / "Set" / "A", "A", (4, 6, 5, 7))
    library(s)
    c, w = put(s)
    page = TestClient(create_app(s)).get("/play").text
    assert 'data-over="Set"' in page and f'plan("{play_over.KIND}"' in page
    c.execute("UPDATE plays SET state = 'removed'")
    assert planned(c, w)[0] == "stopped"
    c.close()
