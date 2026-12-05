"""Rule 1 (the guarded write) and rule 3 (FLAC over ALAC) on real files.
Needs the audio tools: runs in the image."""

import csv
import os
import shutil
from datetime import datetime

import pytest

from yamlo import audio, fixtures, twins, write

pytestmark = pytest.mark.skipif(
    not all(shutil.which(t) for t in ("ffmpeg", "ffprobe", "flac")), reason="needs ffmpeg and flac (the image has them)"
)

OLD = 1_000_000_000  # 2001: an mtime the write must move


@pytest.fixture
def track(tmp_path):
    def make(ext, codec):
        p = tmp_path / "album" / f"01 t.{ext}"
        p.parent.mkdir(exist_ok=True)
        fixtures.tone(p, 2.0, 440, codec)
        os.utime(p, (OLD, OLD))
        os.utime(p.parent, (OLD, OLD))
        return p

    return make


@pytest.mark.parametrize("ext, codec", [("flac", fixtures.FLAC), ("mp3", fixtures.MP3), ("wv", fixtures.WV),
                                        ("wav", fixtures.WAV)])  # fmt: skip
def test_tags_written_audio_kept_mtimes_moved(track, ext, codec):
    p = track(ext, codec)
    before = audio.audio_hash(str(p))
    events = []
    write.write_tags(str(p), {"TITLE": ["New"], "TRACKNUMBER": ["1"], "TRACKTOTAL": ["9"]}, log=events.append)
    assert audio.audio_hash(str(p)) == before
    assert p.stat().st_mtime > OLD and p.parent.stat().st_mtime > OLD
    assert events and events[0]["op"] == "tags" and datetime.fromisoformat(events[0]["time"]).utcoffset().seconds == 0
    assert not list(p.parent.glob(".*yamlo-bak"))


def test_mp3_keeps_its_lame_header(track):
    p = track("mp3", fixtures.MP3)
    assert write.has_lame_header(str(p))
    write.write_tags(str(p), {"TITLE": ["New"]})
    assert write.has_lame_header(str(p))


def test_a_hard_linked_file_is_refused_and_untouched(track, tmp_path):
    p = track("flac", fixtures.FLAC)
    os.link(p, tmp_path / "seeding.flac")
    data = p.read_bytes()
    with pytest.raises(write.WriteRefused, match="hard-linked"):
        write.write_tags(str(p), {"TITLE": ["New"]})
    assert p.read_bytes() == data and p.stat().st_mtime == OLD


def test_a_change_to_the_audio_is_put_back(track, tmp_path):
    p = track("flac", fixtures.FLAC)
    data = p.read_bytes()
    other = tmp_path / "other.flac"
    fixtures.tone(other, 2.0, 880, fixtures.FLAC)

    def remux_into_other_audio(path):
        shutil.copyfile(other, path)

    with pytest.raises(write.WriteRefused, match="audio-hash-changed"):
        write.guarded(str(p), remux_into_other_audio)
    assert p.read_bytes() == data
    assert not list(p.parent.glob(".*yamlo-bak"))


def test_a_change_that_fails_part_way_is_put_back(track):
    p = track("flac", fixtures.FLAC)
    data = p.read_bytes()

    def half_write_then_fail(path):
        with open(path, "r+b") as fh:
            fh.seek(len(data) // 2)
            fh.truncate()
        raise OSError("disk went away")

    with pytest.raises(OSError, match="disk went away"):
        write.guarded(str(p), half_write_then_fail)
    assert p.read_bytes() == data
    assert not list(p.parent.glob(".*yamlo-bak"))


def test_a_lost_lame_header_is_put_back(track, monkeypatch):
    p = track("mp3", fixtures.MP3)
    data = p.read_bytes()
    # the audio hash alone would see a remux too; isolate the LAME check
    monkeypatch.setattr(write, "audio_hash", lambda path: ("same", "x"))
    calls = iter([True, False])
    monkeypatch.setattr(write, "has_lame_header", lambda path: next(calls))
    with pytest.raises(write.WriteRefused, match="lame-header-lost"):
        write.guarded(str(p), lambda path: None)
    assert p.read_bytes() == data


# --- FLAC over ALAC ------------------------------------------------------------


@pytest.fixture(scope="module")
def collection(tmp_path_factory):
    return fixtures.make(tmp_path_factory.mktemp("music"))


def rows(log):
    with open(log, encoding="utf-8") as fh:
        return list(csv.reader(fh, delimiter="\t"))


def test_alacs_beside_sound_flacs_go(collection, tmp_path):
    album = tmp_path / "twins"
    shutil.copytree(collection / "2004 - Twins", album)
    gone = twins.remove_alac_twins(str(album), str(tmp_path / "log.tsv"))
    assert len(gone) == 3 and all(why == "FLAC in the same folder" for _, why in gone)
    assert not list(album.glob("*.m4a")) and len(list(album.glob("*.flac"))) == 3
    r = rows(tmp_path / "log.tsv")
    assert len(r) == 3 and r[0][1] == "deleted" and datetime.fromisoformat(r[0][0]).utcoffset().seconds == 0


def test_beside_a_damaged_flac_the_clean_copy_stays(collection, tmp_path):
    """The folder rule does not apply where a FLAC fails flac -t; ALACs that
    are exact twins of sound FLACs still go by the album rule, and the twin
    of the damaged FLAC, the only clean copy of that track, stays."""
    album = tmp_path / "damaged"
    shutil.copytree(collection / "2005 - Damaged Twins", album)
    gone = twins.remove_alac_twins(str(album), str(tmp_path / "log.tsv"))
    assert sorted(os.path.basename(p) for p, _ in gone) == ["02 Two.m4a", "03 Three.m4a"]
    assert all(why == "identical audio to a FLAC in the album" for _, why in gone)
    assert [p.name for p in album.glob("*.m4a")] == ["01 One.m4a"]


def test_elsewhere_in_the_album_only_identical_audio_goes(tmp_path):
    album = tmp_path / "a"
    (album / "CD1").mkdir(parents=True)
    (album / "Bonus").mkdir()
    fixtures.tone(album / "CD1" / "01.flac", 2.0, 440, fixtures.FLAC)
    fixtures.tone(album / "Bonus" / "same.m4a", 2.0, 440, fixtures.ALAC)
    fixtures.tone(album / "Bonus" / "other.m4a", 2.0, 990, fixtures.ALAC)
    gone = twins.remove_alac_twins(str(album), str(tmp_path / "log.tsv"))
    assert [os.path.basename(p) for p, _ in gone] == ["same.m4a"]
    assert (album / "Bonus" / "other.m4a").exists()
    # tree=False: the same-folder rule only
    fixtures.tone(album / "Bonus" / "same2.m4a", 2.0, 440, fixtures.ALAC)
    assert twins.remove_alac_twins(str(album), str(tmp_path / "log2.tsv"), tree=False) == []


def test_aac_beside_flac_stays(tmp_path):
    album = tmp_path / "aac"
    album.mkdir()
    fixtures.tone(album / "01.flac", 2.0, 440, fixtures.FLAC)
    fixtures.tone(album / "01.m4a", 2.0, 440, ["-c:a", "aac", "-b:a", "128k"])
    assert twins.remove_alac_twins(str(album), str(tmp_path / "log.tsv")) == []
    assert (album / "01.m4a").exists()


def test_plan_only_deletes_nothing(collection, tmp_path):
    album = tmp_path / "plan"
    shutil.copytree(collection / "2004 - Twins", album)
    gone = twins.remove_alac_twins(str(album), str(tmp_path / "log.tsv"), apply=False)
    assert len(gone) == 3 and len(list(album.glob("*.m4a"))) == 3
    assert rows(tmp_path / "log.tsv")[0][1] == "would delete"
