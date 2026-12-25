"""Tracks numbered by a record's sides are matched in the record's order."""

import shutil

import pytest

pytest.importorskip("beets")

from beets.autotag import TrackInfo  # noqa: E402
from beets.autotag.match import assign_items  # noqa: E402
from beets.library import Item  # noqa: E402

from yamlo import fixtures  # noqa: E402
from yamlo.beets import PLUGINS  # noqa: E402
from yamlo.beetsplug import sides  # noqa: E402

TOOLS = all(shutil.which(t) for t in ("ffmpeg", "ffprobe", "flac"))


@pytest.mark.parametrize(
    "tag, found",
    [
        ("A1", [("A", 1)]),
        ("b02", [("B", 2)]),
        ("A01,A02", [("A", 1), ("A", 2)]),
        ("A1 & A2", [("A", 1), ("A", 2)]),
        ("1", []),
        ("01/12", []),
        ("A", []),
        ("A1/5", []),
        ("", []),
    ],
)
def test_a_tag_that_is_a_side(tag, found):
    assert sides.marks(tag) == found


@pytest.mark.parametrize(
    "name, found",
    [
        ("A1 - Artist - (Untitled).flac", [("A", 1)]),
        ("B02. Title.flac", [("B", 2)]),
        ("[A1] Title.flac", [("A", 1)]),
        ("A01,A02 - Title.flac", [("A", 1), ("A", 2)]),
        ("01 - A1.flac", []),
        ("A100 Title.flac", []),
        ("U2 Live.flac", [("U", 2)]),  # one file's reading; the set as a whole refuses it
        ("Title.flac", []),
    ],
)
def test_a_name_that_starts_with_a_side(name, found):
    assert sides.marks(name, sides.NAME) == found


def of(*tags):
    return sides.places([sides.marks(t) for t in tags])


def test_places_on_the_record():
    assert of("B1", "A2", "A1", "B2") == [3, 2, 1, 4]
    assert of("A1,A2", "A3,A4", "A5", "B1", "B2,B3") == [1, 2, 3, 4, 5]
    assert of("A1", "B1", "C1", "D1") == [1, 2, 3, 4]  # a double record
    assert of("A1", "A10", *(f"A{n}" for n in range(2, 10))) == [1, 10, 2, 3, 4, 5, 6, 7, 8, 9]


@pytest.mark.parametrize(
    "tags",
    [
        ("A1",),  # one file: nothing to order
        ("A1", "A2", "7"),  # one is no side
        ("A1", "A1", "B1"),  # twice the same
        ("A1", "A3", "B1"),  # a track missing
        ("A2", "A3"),
        ("A1", "C1"),  # a side missing
        ("A1", "C1", "I1", "K1", "U1"),  # sides named by other letters: their order is not known
        ("B1", "B2"),
    ],
)
def test_anything_but_a_full_set_is_left_alone(tags):
    assert of(*tags) is None


# A record of untitled tracks: (side, the rip's seconds, the release's seconds)
RECORD = [("A01,A02", 271.0, 271), ("A03,A04", 267.4, 267), ("A05", 188.9, 189), ("A06", 252.3, 252),
          ("B01", 172.5, 173), ("B02,B03", 277.8, 278), ("B04", 263.3, 263), ("B05", 209.4, 209)]  # fmt: skip


@pytest.mark.parametrize("ours", [True, False])
def test_untitled_tracks_keep_their_order(ours, monkeypatch):
    """Without the numbers beets mixes these up: when that stops being so,
    it reads side numbers itself (or compares lengths closer) and the plugin
    can go."""
    items = [Item(title="(Untitled)", length=s, track=0, path=f"/x/{side} - (Untitled).flac".encode())
             for side, s, _ in RECORD]  # fmt: skip
    tracks = [TrackInfo(title=f"Part {n}", length=want, index=n, medium=1, medium_index=n)
              for n, (_, _, want) in enumerate(RECORD, 1)]  # fmt: skip
    if ours:
        monkeypatch.setattr(sides, "track_tag", lambda p: "")
        assert sides.number(items)
    pairs, extra_items, extra_tracks = assign_items(items, tracks)
    assert not extra_items and not extra_tracks
    got = [t.index for _, t in sorted(pairs, key=lambda p: p[0].path)]
    assert (got == list(range(1, 9))) is ours


def test_numbers_a_file_has_are_kept():
    items = [Item(track=2, path=b"/x/A1 - One.flac"), Item(track=0, path=b"/x/A2 - Two.flac")]
    assert not sides.number(items)
    assert [i.track for i in items] == [2, 0]


def test_the_plugin_is_loaded():
    assert "sides" in PLUGINS


@pytest.mark.skipif(not TOOLS, reason="needs ffmpeg and flac (the image has them)")
@pytest.mark.parametrize("ext, codec", [("flac", fixtures.FLAC), ("mp3", ["-c:a", "libmp3lame"])])
def test_the_tag_is_read_from_the_file(tmp_path, ext, codec):
    import mutagen
    from mutagen.id3 import TRCK

    files = fixtures._tracks(tmp_path / "Album", ext, codec, fixtures.TRACKS[:3])
    for p, side in zip(files, ("B1", "A2", "A1"), strict=True):
        f = mutagen.File(p)
        if ext == "mp3":
            f.tags.add(TRCK(encoding=3, text=[side]))
        else:
            f["tracknumber"] = side
        f.save()
    items = [Item.from_path(str(p).encode()) for p in files]
    assert [i.track for i in items] == [0, 0, 0]
    assert sides.number(items)
    assert [i.track for i in items] == [3, 2, 1]
