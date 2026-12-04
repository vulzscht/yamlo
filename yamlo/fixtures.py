"""A small music collection for tests, made of sine tones (no real music).

    yamlo fixtures <dir>

Each album is one case the code has to handle:

  2001 - Image Album/          a FLAC disc image and its cue; the cue's FILE
                               line names a .wav (as rippers often leave it)
  2002 - WavPack Image/        a WavPack image and its cue
  2003 - MP3 Image/            an MP3 image with a LAME header, and its cue
  2004 - Twins/                each track as FLAC and as ALAC, same audio
  2005 - Damaged Twins/        a truncated FLAC beside a good ALAC
  2006 - Mojibake/             MP3 tags written as CP1251 bytes in Latin-1
  2007 - Placeholder Cue/      a cue naming "Unknown Artist - Unknown
                               Title.wav" with tracks "Track01"...
  2008 - Linked/               a FLAC hard-linked from ../_seeding/
  2009 - Two Discs/CD1, CD2/   a two-disc album in disc folders
  2010 - Box/                  four disc folders and release.json: a box
                               whose songs repeat on a vinyl and a live medium

Track lengths are whole CD sectors (588 samples at 44.1 kHz), so the images
and their tracks also give a TOC.
"""

import json
import os
import subprocess
from pathlib import Path

RATE = 44100
SECTOR = 588


def _sectors(seconds: float) -> int:
    return round(seconds * RATE / SECTOR)


def _seconds(sectors: int) -> float:
    return sectors * SECTOR / RATE


def ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


def tone(path: Path, seconds: float, freq: int, codec_args: list[str]) -> None:
    """A sine tone of exactly `seconds` (rounded to whole sectors), stereo 16-bit 44.1 kHz."""
    samples = _sectors(seconds) * SECTOR
    ffmpeg(
        "-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate={RATE}",
        "-af", f"atrim=end_sample={samples},aformat=sample_fmts=s16:channel_layouts=stereo",
        *codec_args, str(path),
    )  # fmt: skip


def concat(parts: list[Path], out: Path, codec_args: list[str]) -> None:
    listing = out.with_suffix(".txt")
    listing.write_text("".join(f"file '{p.resolve()}'\n" for p in parts))
    ffmpeg("-f", "concat", "-safe", "0", "-i", str(listing), *codec_args, str(out))
    listing.unlink()


def cue(path: Path, file_name: str, performer: str, title: str, tracks: list[tuple[str, float]]) -> None:
    lines = [f'PERFORMER "{performer}"', f'TITLE "{title}"', f'FILE "{file_name}" WAVE']
    pos = 0
    for n, (name, seconds) in enumerate(tracks, 1):
        m, s, f = pos // (60 * 75), (pos // 75) % 60, pos % 75
        lines += [f"  TRACK {n:02d} AUDIO", f'    TITLE "{name}"', f"    INDEX 01 {m:02d}:{s:02d}:{f:02d}"]
        pos += _sectors(seconds)
    path.write_text("\r\n".join(lines) + "\r\n", encoding="utf-8")


FLAC = ["-c:a", "flac"]
WAV = ["-c:a", "pcm_s16le"]
WV = ["-c:a", "wavpack"]
ALAC = ["-c:a", "alac"]
MP3 = ["-c:a", "libmp3lame", "-b:a", "192k"]

TRACKS = [("One", 4.0, 440), ("Two", 5.5, 550), ("Three", 3.2, 660)]


def _image(folder: Path, image_name: str, cue_file_line: str, codec: list[str], tracks=TRACKS) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    parts = []
    for i, (_, seconds, freq) in enumerate(tracks):
        p = folder / f".part{i}.wav"
        tone(p, seconds, freq, WAV)
        parts.append(p)
    concat(parts, folder / image_name, codec)
    for p in parts:
        p.unlink()
    cue(folder / (Path(image_name).stem + ".cue"), cue_file_line, "Fixture Artist", folder.name,
        [(n, s) for n, s, _ in tracks])  # fmt: skip


def _tracks(
    folder: Path, ext: str, codec: list[str], tracks=TRACKS, tags: bool = True, album: str | None = None
) -> list[Path]:
    folder.mkdir(parents=True, exist_ok=True)
    out = []
    for n, (name, seconds, freq) in enumerate(tracks, 1):
        p = folder / f"{n:02d} {name}.{ext}"
        meta = (
            [
                "-metadata",
                f"title={name}",
                "-metadata",
                f"track={n}",
                "-metadata",
                "artist=Fixture Artist",
                "-metadata",
                f"album={album or folder.name}",
            ]
            if tags
            else []
        )
        tone(p, seconds, freq, meta + codec)
        out.append(p)
    return out


def _mojibake_mp3(folder: Path) -> None:
    """ID3 text frames holding CP1251 bytes but marked Latin-1, as old Russian rips do."""
    from mutagen.id3 import ID3, TALB, TIT2, TPE1

    folder.mkdir(parents=True, exist_ok=True)
    p = folder / "01 Track.mp3"
    tone(p, 3.0, 500, MP3)

    def latin(text: str) -> str:
        return text.encode("cp1251").decode("latin-1")

    tags = ID3()
    tags.add(TIT2(encoding=0, text=latin("Песня")))
    tags.add(TPE1(encoding=0, text=latin("Клара Румянова")))
    tags.add(TALB(encoding=0, text=latin("Сказки")))
    tags.save(p)


def _box(folder: Path) -> None:
    """Four disc folders and the release they come from. The release has six
    media: the four CDs, a vinyl repeating CD1's songs, and a live disc
    repeating two of CD2's at near-equal lengths."""
    discs = {
        "CD1": [("Alpha", 4.0, 300), ("Beta", 5.0, 320)],
        "CD2": [("Gamma", 6.0, 340), ("Delta", 3.5, 360), ("Epsilon", 4.5, 380)],
        "CD3": [("Zeta", 5.2, 400)],
        "CD4 - Hi-Res": [("Eta", 4.4, 420), ("Theta", 3.9, 440)],
    }
    media = [
        {"format": "CD", "tracks": [[n, s] for n, s, _ in discs["CD1"]]},
        {"format": "CD", "tracks": [[n, s] for n, s, _ in discs["CD2"]]},
        {"format": "CD", "tracks": [[n, s] for n, s, _ in discs["CD3"]]},
        {"format": "DVD-Audio", "tracks": [[n, s] for n, s, _ in discs["CD4 - Hi-Res"]]},
        {"format": '12" Vinyl', "tracks": [[n, s + 0.5] for n, s, _ in discs["CD1"]]},
        {"format": "CD", "tracks": [["Gamma (live)", 6.8], ["Delta (live)", 3.4]]},
    ]
    for name, tracks in discs.items():
        _tracks(folder / name, "flac", FLAC, tracks, album=folder.name)
    (folder / "release.json").write_text(json.dumps({"title": "Box", "media": media}, indent=1))


def make(root: Path) -> Path:
    a = root / "Fixture Artist"
    _image(a / "2001 - Image Album", "image.flac", "image.wav", FLAC)
    _image(a / "2002 - WavPack Image", "image.wv", "image.wv", WV)
    _image(a / "2003 - MP3 Image", "image.mp3", "image.mp3", MP3)
    _tracks(a / "2004 - Twins", "flac", FLAC)
    _tracks(a / "2004 - Twins", "m4a", ALAC)
    damaged = _tracks(a / "2005 - Damaged Twins", "flac", FLAC)
    _tracks(a / "2005 - Damaged Twins", "m4a", ALAC)
    with open(damaged[0], "r+b") as fh:  # cut the first FLAC short: flac -t fails
        fh.truncate(os.path.getsize(damaged[0]) // 2)
    _mojibake_mp3(a / "2006 - Mojibake")
    _image(a / "2007 - Placeholder Cue", "image.flac", "Unknown Artist - Unknown Title.wav", FLAC,
           [("Track01", 3.0, 700), ("Track02", 3.0, 720)])  # fmt: skip
    seeding = root / "_seeding"
    seeding.mkdir(parents=True, exist_ok=True)
    src = _tracks(seeding, "flac", FLAC, TRACKS[:1])[0]
    (a / "2008 - Linked").mkdir(parents=True, exist_ok=True)
    os.link(src, a / "2008 - Linked" / src.name)
    _tracks(a / "2009 - Two Discs" / "CD1", "flac", FLAC, TRACKS[:2], album="2009 - Two Discs")
    _tracks(a / "2009 - Two Discs" / "CD2", "flac", FLAC, TRACKS[2:], album="2009 - Two Discs")
    _box(a / "2010 - Box")
    return a
