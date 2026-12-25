"""Artwork and rip files come from an album's own folders, never from the
releases beside it."""

import os
import shutil
from pathlib import Path

import pytest

path_utils = pytest.importorskip("beetsplug.path_utils")

from yamlo import fixtures  # noqa: E402
from yamlo.beets import PLUGINS, Beets  # noqa: E402
from yamlo.beetsplug import ownextras  # noqa: E402

TOOLS = all(shutil.which(t) for t in ("ffmpeg", "ffprobe", "flac", "beet"))
JPG = b"\xff\xd8\xff\xe0 not really a jpeg"


@pytest.fixture(autouse=True)
def fresh():
    ownextras.holds_audio.cache_clear()
    ownextras.is_disc.cache_clear()


def folder(root: Path, name: str, *files: str) -> Path:
    for f in files:
        p = root / name / f
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x")
    return root / name


@pytest.mark.parametrize(
    "name, before",
    [
        ("Album CD1", "album"),
        ("Album [Disc 1]", "album"),
        ("Album (2001) - Disk 02", "album 2001"),
        ("Альбом диск 2", "альбом"),
        ("CD part 1, UK XYZCD 12", ""),
        # a catalogue number, a count of discs, a year: no disc
        ("2001 - Album (XYZCD92)", None),
        ("2008 - Album (H9XCD02)", None),
        ("Artist-Album-(NEWCD9045)-3CD-2009", None),
        ("Album (DCD) 2011", None),
        ("Album [2cd, Label, 514]", None),
        ("Album CD 2009", None),
        ("Album", None),
    ],
)
def test_what_names_a_disc(name, before):
    assert ownextras.set_name(name) == before


def test_a_disc_only_among_discs_of_its_set(tmp_path):
    lone = folder(tmp_path / "a", "Album [Disc 1]", "1.flac")
    folder(tmp_path / "a", "Album [Disc 2]", "1.flac")
    folder(tmp_path / "a", "Scans", "front.jpg")
    assert ownextras.is_disc(lone)
    mixed = folder(tmp_path / "b", "Album [Disc 1]", "1.flac")
    folder(tmp_path / "b", "Another Album", "CD1/1.flac")
    assert not ownextras.is_disc(mixed)
    assert ownextras.is_disc(folder(tmp_path / "b" / "Another Album", "CD1", "1.flac"))
    assert not ownextras.is_disc(folder(tmp_path / "c", "2001 - Album (XYZCD92)", "1.flac"))


def test_a_sweep_leaves_out_folders_with_audio(tmp_path):
    top = folder(tmp_path, "Album", "01.flac", "front.jpg", "Scans/back.jpg", "Bonus/01.flac", "Bonus/bonus.jpg",
                 "Other/CD1/01.ape", "Other/Scans/other.jpg")  # fmt: skip
    got = ownextras.own_files(top, [], {"flac": "FLAC"})
    assert sorted(str(p.relative_to(top)) for p in got) == ["Scans/back.jpg", "front.jpg"]


def test_filetote_asks_ours():
    ownextras.install()
    assert path_utils.is_multidisc is ownextras.is_disc
    assert path_utils.discover_artifacts is ownextras.own_files
    assert "ownextras" in PLUGINS


@pytest.mark.skipif(not TOOLS, reason="needs ffmpeg, flac and beet (the image has them)")
@pytest.mark.parametrize("ours", [True, False])
def test_an_import_takes_nothing_from_the_release_beside_it(tmp_path, ours):
    """Two discs in one folder with a catalogue number in its name. Without
    the plugin the neighbour's scans go along: when that stops being so,
    filetote was mended and the plugin can go."""
    from mutagen.flac import FLAC

    artist = tmp_path / "music" / "Fixture Artist"
    album = artist / "2001 - Two Discs (XYZCD92)"
    for n, p in enumerate(fixtures._tracks(album, "flac", fixtures.FLAC, fixtures.TRACKS[:2], album="Two Discs"), 1):
        f = FLAC(p)
        f["discnumber"], f["disctotal"] = str(n), "2"
        f.save()
    (album / "inlay.jpg").write_bytes(JPG)
    other = artist / "2003 - Other"
    fixtures._tracks(other, "flac", fixtures.FLAC, fixtures.TRACKS[2:])
    (other / "Scans").mkdir()
    (other / "Scans" / "back.jpg").write_bytes(JPG)
    (artist / "artist.jpg").write_bytes(JPG)
    plugins = ["inline", "filetote"] + (["ownextras"] if ours else [])
    b = Beets(str(tmp_path / "beets"), str(tmp_path / "library"), plugins=plugins)
    r = b.import_folders([str(album)], overlay="move", as_is=True)
    assert r.returncode == 0, r.stderr[-500:]
    got = {f for _, _, fs in os.walk(tmp_path / "library") for f in fs if f.endswith(".jpg")}
    assert got == ({"inlay.jpg"} if ours else {"inlay.jpg", "back.jpg", "artist.jpg"}), r.stderr[-500:]
    assert (other / "Scans" / "back.jpg").exists() is ours
