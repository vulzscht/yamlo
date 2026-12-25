"""Tracks numbered by the sides of a record, matched in that order.

A rip of a record often numbers its tracks A1, A2, B1. beets reads such a
number as 0, so nothing about a track's place counts when it lays the files
onto a release's tracks. Titles tell them apart, but on a record of untitled
tracks only the lengths are left, and lengths within ten seconds of each
other count as equal: two tracks can change places.

Before the match, here, the files of an album whose numbers are all sides
get the place they have on the record (A1, A2, B1 are 1, 2, 3), in memory:
the match writes the release's own numbers.

It takes a full set only: every file has a side number (its tag, or the
start of its name), the sides run from A without a gap, and so do the
numbers on each side. One file may hold several tracks ("A1,A2"). Anything
else is left as beets reads it: a wrong place is worse than none.
"""

import os
import re

from beets import util
from beets.plugins import BeetsPlugin

MARK = r"[A-Z]\d{1,2}"
MARKS = rf"{MARK}(?:\s*[,&+]\s*{MARK})*"
TAG = re.compile(rf"\s*({MARKS})\s*", re.I)
NAME = re.compile(rf"\s*[\[(]?({MARKS})(?=[\s.\-_)\]])", re.I)
TAG_KEYS = ("tracknumber", "TRCK", "Track")  # Vorbis comments, ID3v2, APEv2


def marks(text: str, form=TAG) -> list[tuple[str, int]]:
    """The side numbers a track tag (or, with NAME, the start of a file's
    name) gives: "A01,A02" -> [("A", 1), ("A", 2)]; [] when it is none."""
    m = form.fullmatch(text) if form is TAG else form.match(text)
    return [(x[0].upper(), int(x[1:])) for x in re.findall(MARK, m[1], re.I)] if m else []


def places(files: list[list[tuple[str, int]]]) -> list[int] | None:
    """Each file's place on the record (1, 2, ...), or None when the numbers
    are not a full set of sides."""
    held = sorted(x for f in files for x in f)
    if len(files) < 2 or not all(files) or len(set(held)) != len(held):
        return None
    sides: dict[str, list[int]] = {}
    for side, n in held:
        sides.setdefault(side, []).append(n)
    if list(sides) != [chr(ord("A") + i) for i in range(len(sides))]:
        return None
    if any(ns != list(range(1, len(ns) + 1)) for ns in sides.values()):
        return None
    order = sorted(range(len(files)), key=lambda i: min(files[i]))
    out = [0] * len(files)
    for place, i in enumerate(order, 1):
        out[i] = place
    return out


def track_tag(path: str) -> str:
    """The track number as the file has it, not as a number."""
    import mutagen

    try:
        tags = mutagen.File(path).tags or {}
    except Exception:  # noqa: BLE001 -- a file that does not read has no number
        return ""
    for key in TAG_KEYS:
        if key in tags:
            value = tags[key]
            value = getattr(value, "text", value)  # an ID3 frame
            return str(value[0] if isinstance(value, list) and value else value)
    return ""


def number(items) -> bool:
    """Give the items their places; False when they are not numbered by sides."""
    if any(i.track for i in items):
        return False
    paths = [util.syspath(i.path) for i in items]
    found = places([marks(track_tag(p)) or marks(os.path.basename(p), NAME) for p in paths])
    for item, place in zip(items, found or [], strict=False):
        item.track = place
    return bool(found)


class Sides(BeetsPlugin):
    def __init__(self):
        super().__init__()
        self.register_listener("import_task_start", self.start)

    def start(self, session, task):
        if task.is_album and number(task.items):
            self._log.info("numbered by sides: {} tracks in the record's order", len(task.items))
