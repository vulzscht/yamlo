"""normalise: cue parsing (pure), then plan, apply and verify on the fixture
collection (needs the audio tools: runs in the image)."""

import hashlib
import json
import os
import shutil

import pytest

from yamlo import audio, decode, fixtures
from yamlo.normalise import apply as ap
from yamlo.normalise.cue import decode_cue, parse_cue_text, resolve
from yamlo.normalise.pcm import mp3_frames
from yamlo.normalise.plan import plan, plan_dir

needs_tools = pytest.mark.skipif(
    not all(shutil.which(t) for t in ("ffmpeg", "ffprobe", "flac", "wavpack", "wvunpack")),
    reason="needs ffmpeg, flac and wavpack (the image has them)",
)

# --- cue sheets (pure) ----------------------------------------------------------

CUE = """REM GENRE Rock
REM DATE 1999
CATALOG 4006381333931
PERFORMER "Band"
TITLE "Album"
FILE "image.wav" WAVE
  TRACK 01 AUDIO
    TITLE "One"
    INDEX 01 00:00:00
  TRACK 02 AUDIO
    TITLE "Two"
    PERFORMER "Guest"
    INDEX 00 03:59:70
    INDEX 01 04:00:00
"""


def test_parse_cue():
    p = parse_cue_text(CUE)
    assert p["album"] == {"genre": "Rock", "date": "1999", "catalog": "4006381333931", "performer": "Band",
                          "title": "Album"}  # fmt: skip
    f = p["files"][0]
    assert f["file"] == "image.wav" and [t["title"] for t in f["tracks"]] == ["One", "Two"]
    assert f["tracks"][1]["idx"] == {0: (3 * 60 + 59) * 75 + 70, 1: 4 * 60 * 75}
    assert f["tracks"][1]["performer"] == "Guest"


def test_gaps_appended_cue_belongs_to_the_file_at_index_01():
    text = """FILE "01.wav" WAVE
  TRACK 01 AUDIO
    INDEX 01 00:00:00
  TRACK 02 AUDIO
    INDEX 00 03:00:00
FILE "02.wav" WAVE
    INDEX 01 00:00:00
"""
    files = parse_cue_text(text)["files"]
    assert [len(f["tracks"]) for f in files] == [1, 1]


def test_resolve_by_stem():
    assert resolve("image.wav", {"image.flac", "other.flac"}) == ("image.flac", False)
    assert resolve("image.flac", {"image.flac"}) == ("image.flac", True)
    assert resolve("C:\\rips\\disc.wav", {"disc.iso.wv"}) == ("disc.iso.wv", False)
    assert resolve("nothing.wav", {"image.flac"}) == (None, False)


def test_decode_cue_code_pages():
    jp = 'TITLE "ひだまりスケッチ"\n'.encode("cp932")
    assert decode_cue(jp)[1] == "cp932"
    ru = 'TITLE "Песни"\n'.encode("cp1251")
    assert decode_cue(ru) == ('TITLE "Песни"\n', "cp1251")


# --- plan, apply, verify on fixtures -----------------------------------------


@pytest.fixture(scope="module")
def pristine(tmp_path_factory):
    return fixtures.make(tmp_path_factory.mktemp("pristine"))


@pytest.fixture
def share(pristine, tmp_path):
    root = tmp_path / "music"
    shutil.copytree(pristine.parent, root, copy_function=shutil.copy2)
    # the hard link does not survive a copy: make it again
    linked = root / "Fixture Artist" / "2008 - Linked"
    seeded = next((root / "_seeding").glob("*.flac"))
    for f in linked.glob("*.flac"):
        f.unlink()
        os.link(seeded, f)
    return root


@pytest.fixture
def ctx(share, tmp_path):
    return ap.Ctx(str(tmp_path / "work-out"), str(share), str(tmp_path / "scratch"))


def ops_for(share, album):
    return plan_dir(str(share / "Fixture Artist" / album))


def pcm(path):
    out = audio.pcm_md5(str(path))
    assert out
    return out


@needs_tools
def test_plan_finds_every_case(share, tmp_path):
    ops = plan([str(share / "Fixture Artist")], str(tmp_path / "plan"), str(share))
    by = {(os.path.basename(o["dir"]), o["op"]) for o in ops}
    assert ("2001 - Image Album", "split") in by
    assert ("2002 - WavPack Image", "split") in by
    assert ("2003 - MP3 Image", "split") in by
    assert ("2006 - Mojibake", "retag") in by
    assert ("2007 - Placeholder Cue", "split") in by  # the cue's FILE names nothing: found by the cue's own name
    assert not any(d in ("2004 - Twins", "2008 - Linked", "2009 - Two Discs") for d, _ in by)
    assert {"plan.json", "plan.tsv", "plan.md"} <= set(os.listdir(tmp_path / "plan"))


@needs_tools
@pytest.mark.parametrize("album, ext", [("2001 - Image Album", "flac"), ("2002 - WavPack Image", "wv")])
def test_split_lossless_image(share, ctx, album, ext):
    ops = ops_for(share, album)
    image = share / "Fixture Artist" / album / ops[0]["src"]
    whole = pcm(image)
    counts = ap.apply(ops, ctx)
    assert counts == {("split", "ok"): 1}
    tracks = sorted((share / "Fixture Artist" / album).glob(f"*.{ext}"))
    assert [t.name for t in tracks] == [f"01 - One.{ext}", f"02 - Two.{ext}", f"03 - Three.{ext}"]
    assert not image.exists() and (share / "Fixture Artist" / album / "image.cue").exists()
    assert ap.os.path.exists(os.path.join(ctx.out, "originals", "Fixture Artist", album, image.name))
    # the tracks are the image, sample for sample
    joined = share / "joined.wav"
    listing = share / "list.txt"
    listing.write_text("".join(f"file '{t}'\n" for t in tracks))
    fixtures.ffmpeg("-f", "concat", "-safe", "0", "-i", str(listing), "-c:a", "pcm_s16le", str(joined))
    assert pcm(joined) == whole


SIDES = """PERFORMER "Band"
TITLE "Record"
FILE "side A.flac" WAVE
  TRACK 01 AUDIO
    TITLE "One"
    INDEX 01 00:00:00
  TRACK 02 AUDIO
    TITLE "Two"
    INDEX 01 00:01:00
FILE "side B.flac" WAVE
  TRACK 03 AUDIO
    TITLE "Three"
    INDEX 01 00:00:00
FILE "side C.flac" WAVE
  TRACK 04 AUDIO
    TITLE "Four"
    INDEX 01 00:00:00
"""


def record(folder, *titled):
    """A rip with a file per side; `titled` sides have a title in their tags."""
    folder.mkdir()
    for n, side in enumerate("ABC"):
        named = ["-metadata", "title=Own title"] if side in titled else []
        fixtures.ffmpeg("-f", "lavfi", "-i", f"sine=frequency={300 + 100 * n}:duration=3", *named,
                        str(folder / f"side {side}.flac"))  # fmt: skip
    (folder / "LP.cue").write_text(SIDES)
    return folder


@needs_tools
def test_record_sides_with_one_track_are_not_the_tracks_of_the_others(tmp_path):
    lp = record(tmp_path / "LP")
    whole = pcm(lp / "side B.flac")
    ops = plan_dir(str(lp))
    assert [(o["op"], o["src"], o["tracks"], o["disc"], o["discs"]) for o in ops] == [
        ("split", "side A.flac", 2, 1, 3), ("split", "side B.flac", 1, 2, 3), ("split", "side C.flac", 1, 3, 3),
    ]  # fmt: skip
    assert ap.apply(ops, ap.Ctx(str(tmp_path / "out"), str(tmp_path), str(tmp_path / "scratch"))) == {
        ("split", "ok"): 3}  # fmt: skip
    assert sorted(f.name for f in lp.glob("*.flac")) == [
        "1-01 - One.flac", "1-02 - Two.flac", "2-01 - Three.flac", "3-01 - Four.flac"]  # fmt: skip
    assert pcm(lp / "2-01 - Three.flac") == whole


@needs_tools
def test_a_side_with_a_title_of_its_own_is_a_track_already(tmp_path):
    lp = record(tmp_path / "LP", "B")
    assert [o["src"] for o in plan_dir(str(lp))] == ["side A.flac", "side C.flac"]


def behind_a_disc_image(wv, out, cue_text=""):
    """An .iso.wv: an ISO 9660 image's first sectors, the WavPack, a scan."""
    from mutagen.apev2 import APEv2

    front = b"\0" * 32768 + b"\x01CD001\x01" + b"BACK.JPG;1 wvpk not a block"
    out.write_bytes(front.ljust(55296, b"\0") + wv.read_bytes() + b"\0" * 700 + b"\xff\xd8 a scan" * 99)
    tags = APEv2()
    tags["Album"] = "In A Disc Image"
    if cue_text:
        tags["Cuesheet"] = cue_text
    tags.save(str(out))


@needs_tools
@pytest.mark.parametrize("name", ["image.iso.wv", "only called.wv"])
def test_a_wavpack_behind_a_disc_image_decodes_and_splits(share, ctx, name):
    album = share / "Fixture Artist" / "2002 - WavPack Image"
    plain, image = album / "image.wv", album / name
    whole, h = pcm(plain), audio.audio_hash(str(plain))
    behind_a_disc_image(plain, image, (album / "image.cue").read_text())
    plain.unlink()
    (album / "image.cue").unlink()
    r = decode.check(str(image))
    assert (r.codec, r.error, r.ok) == ("wavpack", None, True)
    assert audio.audio_hash(str(image)) == h and pcm(image) == whole
    ops = ops_for(share, album.name)
    assert [(o["op"], o["src"], round(o["duration"], 1)) for o in ops] == [("split", name, 12.7)]
    assert ap.apply(ops, ctx) == {("split", "ok"): 1}
    tracks = sorted(album.glob("*.wv"))
    assert [t.name for t in tracks] == ["01 - One.wv", "02 - Two.wv", "03 - Three.wv"]
    joined, listing = share / "joined.wav", share / "list.txt"
    listing.write_text("".join(f"file '{t}'\n" for t in tracks))
    fixtures.ffmpeg("-f", "concat", "-safe", "0", "-i", str(listing), "-c:a", "pcm_s16le", str(joined))
    assert pcm(joined) == whole


@needs_tools
def test_a_damaged_wavpack_behind_a_disc_image_still_stops(share):
    album = share / "Fixture Artist" / "2002 - WavPack Image"
    image = album / "image.iso.wv"
    behind_a_disc_image(album / "image.wv", image)
    at = 55296 + (album / "image.wv").stat().st_size // 2
    with open(image, "r+b") as fh:
        fh.seek(at)
        fh.write(b"\x5a" * 400)
    r = decode.check(str(image))
    assert r.error is None and not r.ok and r.decode_error
    assert audio.decode_verdict(r.path, r.size, r.codec, r.error) == "stop"
    assert audio.audio_hash(str(image))[0] == "error"


@needs_tools
def test_split_mp3_image_copies_frames(share, ctx):
    album = share / "Fixture Artist" / "2003 - MP3 Image"
    data = (album / "image.mp3").read_bytes()
    frames, _, _ = mp3_frames(data)
    image_audio = b"".join(data[o : o + n] for o, n in frames)
    assert ap.apply(ops_for(share, "2003 - MP3 Image"), ctx) == {("split", "ok"): 1}
    tracks = sorted(album.glob("*.mp3"))
    got = b""
    for t in tracks:
        d = t.read_bytes()
        got += b"".join(d[o : o + n] for o, n in mp3_frames(d)[0])
    assert hashlib.md5(got).digest() == hashlib.md5(image_audio).digest() and len(tracks) == 3


@needs_tools
def test_retag_redecodes_and_keeps_the_audio(share, ctx):
    from mutagen.id3 import ID3

    f = share / "Fixture Artist" / "2006 - Mojibake" / "01 Track.mp3"
    before = audio.audio_hash(str(f))
    assert ap.apply(ops_for(share, "2006 - Mojibake"), ctx) == {("retag", "ok"): 1}
    assert str(ID3(f)["TPE1"].text[0]) == "Клара Румянова"
    assert audio.audio_hash(str(f)) == before


@needs_tools
def test_image_over_alac_tracks_is_split_to_flac_and_takes_their_tags(share, ctx):
    album = share / "Fixture Artist" / "2001 - Image Album"
    for n, (name, seconds, freq) in enumerate(fixtures.TRACKS, 1):
        fixtures.tone(album / f"{n:02d} {name}.m4a", seconds, freq,
                      ["-metadata", f"title=Real {name}", "-metadata", "artist=Real Band"] + fixtures.ALAC)  # fmt: skip
    ops = ops_for(share, "2001 - Image Album")
    assert ops[0]["op"] == "redundant"
    assert ap.apply(ops, ctx) == {("redundant", "ok"): 1}
    flacs = sorted(album.glob("*.flac"))
    assert [f.name for f in flacs] == ["01 - Real One.flac", "02 - Real Two.flac", "03 - Real Three.flac"]
    assert not list(album.glob("*.m4a"))
    moved = os.listdir(os.path.join(ctx.out, "originals", "Fixture Artist", "2001 - Image Album"))
    assert len(moved) == 4  # the image and the three ALACs


@needs_tools
def test_convert_tta(share, ctx):
    d = share / "Fixture Artist" / "2011 - TTA"
    d.mkdir()
    fixtures.tone(d / "01 x.tta", 2.0, 500, ["-c:a", "tta"])
    want = pcm(d / "01 x.tta")
    ops = ops_for(share, "2011 - TTA")
    assert [o["op"] for o in ops] == ["convert"]
    assert ap.apply(ops, ctx) == {("convert", "ok"): 1}
    assert pcm(d / "01 x.flac") == want and not (d / "01 x.tta").exists()


@needs_tools
def test_resume_and_verify(share, ctx):
    ops = ops_for(share, "2001 - Image Album")
    ap.apply(ops, ctx)
    assert ap.apply(ops, ctx) == {}  # done before
    rows = ap.verify(ctx)
    assert rows and all(not problems for _, problems in rows)
    import csv

    with open(os.path.join(ctx.out, "done.tsv"), encoding="utf-8") as fh:
        row = next(csv.reader(fh, delimiter="\t"))
    assert row[0].endswith("+00:00") and json.loads(row[7])  # UTC, originals listed
