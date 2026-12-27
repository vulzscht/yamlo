"""ReplayGain (volume levelling) of whole discs.

beets works it out for tracks; a disc left whole is no track, so here each
stretch of it that the cue names is measured, the way beets' ffmpeg backend
measures a file (EBU R128, to -18 LUFS, true peak), and the album as the sum
of its tracks. The values go into the album's row and from there into yamlo's
own cue (`file.cue_text`), as REM REPLAYGAIN_* lines: the disc is only read.
Loose tracks beside the discs get them as tags.
"""

import math
import re
import subprocess
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import NamedTuple

from .parts import FRAMES

TARGET = -18.0  # LUFS: ReplayGain 2, beets' 89 dB
OFFSET = -0.691  # ITU-R BS.1770, between a block's power and its loudness
ALBUM = ("rg_album_gain", "rg_album_peak")
TRACK = ("rg_track_gain", "rg_track_peak")


class Unread(Exception):  # noqa: N818 -- an answer: this audio cannot be measured
    pass


class Loud(NamedTuple):
    lufs: float
    peak: float  # 1.0 = full scale
    blocks: int  # those above the gate; 0: silence

    @property
    def gain(self) -> float:
        return TARGET - self.lufs


def read(text: str) -> Loud:
    """What ffmpeg's ebur128 filter said of one stretch."""
    said, _, end = text.rpartition("Summary:")
    lufs = re.search(r"I:\s+(\S+) LUFS\s+Threshold:\s+(\S+) LUFS", end)
    peak = re.search(r"Peak:\s+(\S+) dBFS", end)
    if not lufs or not peak:
        raise Unread("ffmpeg gave no loudness")
    gate = float(lufs[2])
    blocks = sum(float(m) >= gate for m in re.findall(r"^\[Parsed_ebur128.*? M:\s*(\S+)", said, re.M))
    return Loud(float(lufs[1]), 10 ** (float(peak[1]) / 20), blocks)


def measure(path: str, start: int = 0, end: int | None = None) -> Loud:
    """A file from one cue frame up to another; to its end without."""
    cut = (["-ss", f"{start / FRAMES:.6f}"] if start else []) + (
        ["-t", f"{(end - start) / FRAMES:.6f}"] if end is not None else [])  # fmt: skip
    p = subprocess.run(["ffmpeg", "-nostdin", "-nostats", "-hide_banner", *cut, "-i", path, "-map", "a:0",
                        "-filter:a", "ebur128=peak=true", "-f", "null", "-"], capture_output=True)  # fmt: skip
    if p.returncode:
        raise Unread(f"ffmpeg: exit code {p.returncode}")
    return read(p.stdout.decode(errors="replace") + p.stderr.decode(errors="replace"))


def whole(tracks: list[Loud]) -> tuple[float | None, float | None]:
    """(gain, peak) of all of them together; none for silence."""
    n = sum(t.blocks for t in tracks)
    if not n:
        return None, None
    power = sum(t.blocks * 10 ** ((t.lufs - OFFSET) / 10) for t in tracks) / n
    return round(TARGET - (OFFSET + 10 * math.log10(power)), 2), round(max(t.peak for t in tracks), 6)


def level(a: dict, paths: list[list[str]], workers: int = 1, stop: Callable[[], bool] = lambda: False) -> bool:
    """The values into the album's `discs` and `info`; `paths`: each disc's
    files. False when it was stopped; Unread, with nothing changed, when a
    track cannot be measured."""
    jobs = []
    for d, files in zip(a["discs"], paths, strict=True):
        if d["image"]:
            at = [t["start"] for t in d["tracks"]]
            jobs += [(t, files[0], s, e) for t, s, e in zip(d["tracks"], at, [*at[1:], None], strict=True)]
        else:
            jobs += [(t, p, 0, None) for t, p in zip(d["tracks"], files, strict=True)]

    def one(job) -> Loud | None:
        return None if stop() else measure(*job[1:])

    with ThreadPoolExecutor(max(1, workers)) as ex:
        got = list(ex.map(one, jobs))
    if None in got:
        return False
    for (t, *_), g in zip(jobs, got, strict=True):
        t.update(zip(TRACK, (round(g.gain, 2), round(g.peak, 6)) if g.blocks else (None, None), strict=True))
    a["info"].update(zip(ALBUM, whole(got), strict=True))
    return True


def levelled(a: dict) -> bool:
    return ALBUM[0] in a["info"]


def carry(old: dict, new: dict, name: Callable[[str], str]) -> None:
    """The values of an album onto the same discs under another release;
    `name`: a disc's file of `new["discs"]` as `old` calls it."""
    if not levelled(old):
        return
    new["info"].update({k: old["info"][k] for k in ALBUM})
    was = {d["file"] if d["image"] else d["tracks"][0]["file"]: d for d in old["discs"]}
    for d in new["discs"]:
        for t, o in zip(d["tracks"], was[name(d["from"][0])]["tracks"], strict=True):
            t.update({k: o[k] for k in TRACK})


def rem(values: dict, scope: str) -> list[str]:
    """The cue's lines for an album's or a track's values, as other programs
    write them: REM REPLAYGAIN_TRACK_GAIN -7.50 dB."""
    gain, peak = (values.get(f"rg_{scope}_{x}") for x in ("gain", "peak"))
    if gain is None or peak is None:
        return []
    key = f"REM REPLAYGAIN_{scope.upper()}"
    return [f"{key}_GAIN {gain:+.2f} dB", f"{key}_PEAK {peak:.6f}"]


def tags(a: dict, t: dict) -> dict:
    """A loose track's levelling; {} when it was not measured, so that what
    the file has stays."""
    return {k: v[k] for v, keys in ((t, TRACK), (a["info"], ALBUM)) for k in keys if v.get(k) is not None}
