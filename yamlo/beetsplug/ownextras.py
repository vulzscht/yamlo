"""Artwork and rip files come along from an album's own folders only.

filetote brings the files beside an album's audio. For a disc of a set it
also takes everything in the folder above, and it calls a folder a disc when
its name has "cd", "disc" or "vinyl" and then a digit anywhere: a folder
named after a catalogue number ("Album (XYZCD92)") passes, and the scans of
every other release beside it end up in that one album. A folder of releases
that holds a true "Album [Disc 1]" goes the same way.

Here, for filetote:
- A folder is a disc of a set when its name starts with the disc ("CD1"), or
  has it as words of its own ("Album [Disc 1]") while every other folder
  beside it that holds audio is a disc of the same set.
- A subfolder that holds audio is left out of a sweep: it is another disc or
  another release, and its files go with its own audio.
"""

import os
import re
from functools import lru_cache
from pathlib import Path

from beets import util
from beets.plugins import BeetsPlugin
from beetsplug import path_utils

DISC = r"(?:cd|dis[ck]|диск|cassette|vinyl|digital\s+media)(?:[\W_]*part)?[\W_]*\d{1,2}(?!\d)"
STARTS = re.compile(rf"^[\W_]*{DISC}", re.I)
NAMED = re.compile(rf"^(.*?)(?<![^\W_]){DISC}", re.I)
AUDIO = (".flac", ".mp3", ".m4a", ".ape", ".wv", ".wav", ".aif", ".aiff", ".ogg", ".opus", ".wma", ".mpc", ".tta",
         ".tak", ".ofr", ".dsf", ".dff", ".aac", ".mp2", ".mka")  # fmt: skip


@lru_cache(maxsize=4096)
def holds_audio(folder: str) -> bool:
    """Audio in the folder or anywhere under it. The first answer stays: an
    import moves the audio away while filetote still asks."""
    return any(f.lower().endswith(AUDIO) for _, _, files in os.walk(folder) for f in files)


def set_name(name: str) -> str | None:
    """What stands before the disc in a folder's name; None: names no disc."""
    m = NAMED.match(name)
    return re.sub(r"[\W_]+", " ", m[1]).strip().casefold() if m else None


@lru_cache(maxsize=4096)
def is_disc(folder: Path) -> bool:
    if STARTS.match(folder.name):
        return True
    mine = set_name(folder.name)
    if mine is None:
        return False
    beside = [d for d in folder.parent.iterdir() if d.is_dir() and d != folder]
    return all(set_name(d.name) == mine or not holds_audio(str(d)) for d in beside)


def own_files(source_path: Path, ignore, beets_file_types) -> list[Path]:
    """path_utils.discover_artifacts, without the subfolders that hold audio."""
    out, skip = [], [util.bytestring_path(p) for p in ignore]
    for root, dirs, files in util.sorted_walk(util.bytestring_path(source_path), ignore=skip):
        dirs[:] = [d for d in dirs if not holds_audio(os.fsdecode(os.path.join(root, d)))]
        paths = [path_utils.to_path(os.path.join(root, f)) for f in files]
        out += [p for p in paths if not path_utils.is_beets_file_type(p.suffix, beets_file_types=beets_file_types)]
    return out


def install() -> None:
    # filetote calls both through the module, so this is all it takes; a
    # filetote without them is another version, and must fail here
    for name, ours in (("is_multidisc", is_disc), ("discover_artifacts", own_files)):
        getattr(path_utils, name)
        setattr(path_utils, name, ours)


class OwnExtras(BeetsPlugin):
    def __init__(self):
        super().__init__()
        install()
