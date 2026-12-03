"""The fixture collection itself: every case is what it claims to be. Needs
the audio tools, so it runs in the image (docker build --target test)."""

import json
import shutil
import subprocess

import pytest

from yamlo import fixtures

pytestmark = pytest.mark.skipif(
    not all(shutil.which(t) for t in ("ffmpeg", "ffprobe", "flac")), reason="needs ffmpeg and flac (the image has them)"
)


@pytest.fixture(scope="module")
def collection(tmp_path_factory):
    root = tmp_path_factory.mktemp("music")
    return fixtures.make(root)


def duration(path) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        capture_output=True,
        text=True,
        check=True,
    )
    return float(out.stdout)


def flac_ok(path) -> bool:
    return subprocess.run(["flac", "-t", "-s", str(path)], capture_output=True).returncode == 0


def test_images_cover_their_tracks(collection):
    want = sum(fixtures._seconds(fixtures._sectors(s)) for _, s, _ in fixtures.TRACKS)
    for album, image in [("2001 - Image Album", "image.flac"), ("2002 - WavPack Image", "image.wv")]:
        assert abs(duration(collection / album / image) - want) < 0.01
        assert (collection / album / "image.cue").is_file()
    assert flac_ok(collection / "2001 - Image Album" / "image.flac")


def test_cue_names_a_wav_for_a_flac_image(collection):
    text = (collection / "2001 - Image Album" / "image.cue").read_text()
    assert 'FILE "image.wav" WAVE' in text and text.count("TRACK") == 3


def test_mp3_image_has_a_lame_header(collection):
    head = (collection / "2003 - MP3 Image" / "image.mp3").read_bytes()[:4096]
    assert (b"Info" in head or b"Xing" in head) and (b"LAME" in head or b"Lavc" in head)


def test_twins_and_the_damaged_flac(collection):
    twins = collection / "2004 - Twins"
    assert sorted(p.suffix for p in twins.iterdir()) == [".flac"] * 3 + [".m4a"] * 3
    damaged = sorted((collection / "2005 - Damaged Twins").glob("*.flac"))
    assert not flac_ok(damaged[0]) and flac_ok(damaged[1])


def test_mojibake_tags(collection):
    from mutagen.id3 import ID3

    tags = ID3(collection / "2006 - Mojibake" / "01 Track.mp3")
    raw = str(tags["TPE1"].text[0])
    assert tags["TPE1"].encoding == 0
    assert raw.encode("latin-1").decode("cp1251") == "Клара Румянова"


def test_placeholder_cue(collection):
    text = (collection / "2007 - Placeholder Cue" / "image.cue").read_text()
    assert "Unknown Artist - Unknown Title.wav" in text and 'TITLE "Track01"' in text


def test_hard_link(collection):
    f = next((collection / "2008 - Linked").glob("*.flac"))
    assert f.stat().st_nlink == 2


def test_two_discs_and_box(collection):
    assert len(list((collection / "2009 - Two Discs" / "CD1").glob("*.flac"))) == 2
    assert len(list((collection / "2009 - Two Discs" / "CD2").glob("*.flac"))) == 1
    box = collection / "2010 - Box"
    release = json.loads((box / "release.json").read_text())
    assert len(release["media"]) == 6
    assert sorted(p.name for p in box.iterdir() if p.is_dir()) == ["CD1", "CD2", "CD3", "CD4 - Hi-Res"]


def test_lengths_are_whole_sectors(collection):
    for f in (collection / "2009 - Two Discs" / "CD1").glob("*.flac"):
        samples = int(
            subprocess.run(
                ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=duration_ts",
                 "-of", "csv=p=0", str(f)],
                capture_output=True, text=True, check=True,
            ).stdout
        )  # fmt: skip
        assert samples % fixtures.SECTOR == 0
