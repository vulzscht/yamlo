"""The audio hash and the decode rules on real files. Needs the audio tools:
runs in the image (docker build --target test)."""

import shutil

import mutagen
import pytest
from mutagen.flac import FLAC
from mutagen.id3 import ID3, TIT2
from mutagen.mp4 import MP4

from yamlo import audio, fixtures
from yamlo.text import read_tags

pytestmark = pytest.mark.skipif(
    not all(shutil.which(t) for t in ("ffmpeg", "ffprobe", "flac")), reason="needs ffmpeg and flac (the image has them)"
)


@pytest.fixture
def files(tmp_path):
    out = {}
    for ext, codec in (("flac", fixtures.FLAC), ("mp3", fixtures.MP3), ("m4a", fixtures.ALAC), ("wav", fixtures.WAV)):
        p = tmp_path / f"t.{ext}"
        fixtures.tone(p, 2.0, 440, codec)
        out[ext] = p
    return out


def test_hash_kinds(files):
    assert audio.audio_hash(str(files["flac"]))[0] == "flac-md5"
    assert audio.audio_hash(str(files["mp3"]))[0] == "mpeg-frames"
    assert audio.audio_hash(str(files["m4a"]))[0] == "mdat"
    assert audio.audio_hash(str(files["wav"]))[0] == "pcm-md5"


def test_tag_edits_keep_the_hash(files):
    before = {k: audio.audio_hash(str(p)) for k, p in files.items() if k != "wav"}
    f = FLAC(files["flac"])
    f["title"] = "changed"
    f.save()
    t = ID3()
    t.add(TIT2(encoding=3, text="changed"))
    t.save(files["mp3"])
    m = MP4(files["m4a"])
    m["\xa9nam"] = "changed"
    m.save()
    after = {k: audio.audio_hash(str(p)) for k, p in files.items() if k != "wav"}
    assert before == after


def test_flac_and_alac_twins_share_pcm(files):
    assert audio.pcm_md5(str(files["flac"])) == audio.pcm_md5(str(files["m4a"]))
    assert audio.is_alac(str(files["m4a"]))


def test_empty_and_tags_only(tmp_path):
    empty = tmp_path / "e.mp3"
    empty.write_bytes(b"")
    assert audio.audio_hash(str(empty)) == ("empty", "")
    dummy = tmp_path / "#dummy.mp3"
    dummy.write_bytes(b"TAG" + b"\0" * 125)
    assert audio.tags_only(str(dummy))
    assert audio.decode_verdict(str(dummy), 128, "mp3", None) == "ignored: tags only, no audio"
    assert audio.decode_verdict(str(empty), 0, "", "empty file") == "ignored: empty file"


def test_an_id3_tag_in_front_of_a_flac(files, tmp_path):
    bad = tmp_path / "id3.flac"
    t = ID3()
    t.add(TIT2(encoding=3, text="front"))
    t.save(bad)  # an ID3 tag alone
    bad.write_bytes(bad.read_bytes() + files["flac"].read_bytes())
    # flac -t itself reads past an ID3v2 tag in front; other decoders and
    # scanners stop on it, which is when the decode rules see such a file
    assert audio.decodes_without_tags(str(bad))
    assert (
        audio.decode_verdict(str(bad), bad.stat().st_size, "flac", None)
        == "ignored: bad tags, audio clean without them"
    )


def test_truncated_flac_stops(files):
    data = files["flac"].read_bytes()
    files["flac"].write_bytes(data[: len(data) // 2])
    assert not audio.flac_ok(str(files["flac"]))
    assert audio.decode_verdict(str(files["flac"]), len(data) // 2, "flac", None) == "stop"


@pytest.mark.parametrize("n, verdict", [(0, "ignored: bad tags, audio decodes to the end"), (1, "ignored: 1 bad frame"),
                                        (5, "ignored: 5 bad frames"), (6, "stop")])  # fmt: skip
def test_lossy_bad_frames(files, monkeypatch, n, verdict):
    monkeypatch.setattr(audio, "decodes_without_tags", lambda p: False)
    monkeypatch.setattr(audio, "bad_packets", lambda p: (n, ["Error submitting packet to decoder"] * n))
    assert audio.decode_verdict(str(files["mp3"]), 1000, "mp3", None) == verdict


def test_read_tags_mojibake_fixture(tmp_path):
    a = fixtures.make(tmp_path)
    f = mutagen.File(a / "2006 - Mojibake" / "01 Track.mp3")
    kind, tags, cover, cue = read_tags(f)
    assert kind.startswith("id3v2") and not cover and not cue
    from yamlo.text import mojibake

    assert mojibake(tags["artist"]) == "cp1251"
