"""Collections in the downloads: soundtracks, compilations, everything that is
no one artist's. The Downloads page keeps them in a section of their own, and
a comparison holds them against the whole library, since an import files their
albums under many names.

A collection is a name like an artist's, kept in a setting. A person puts one
there or takes it out; a folder no artist has gets one when it is compared,
named after the folder.

The library has a disc when an album there has most of its titles, or as many
tracks of the same lengths in the same order: an import gives a soundtrack's
tracks their names in another script. One song that is on some other album is
not enough, or every compilation would look as if it were there."""

import json
import re
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict

from . import copies, tasks

GROUPS = "various_artists"  # the setting
NEAR = 1.5  # seconds between the lengths of one track
CLOSE = 0.7  # the same on a short disc, where a chance match is likely
SHORT = 6  # tracks: fewer are a short disc
RUN = 0.85  # of the tracks have to follow each other with the same lengths

LEAD = re.compile(r"^\W*(v\W?a\b\W*|various( artists)?\b\W*|ost\b\W*|(19|20)\d\d\b\W*)+", re.I)
TAIL = re.compile(r"\W*\b(original\W+)?(sound\W?tracks?|o\.?s\.?t)\b\.?\W*$", re.I)


def groups(conn) -> list[str]:
    return json.loads(tasks.setting(conn, GROUPS, "[]"))


def mark(conn, name: str, on: bool, who: str = "") -> None:
    have = groups(conn)
    if (name in have) != on:
        now = sorted({*have, name} if on else {*have} - {name})
        tasks.set_setting(conn, GROUPS, json.dumps(now, ensure_ascii=False), who)


def name_of(folder: str) -> str:
    """A collection's name from its folder's: without "VA -", a year, what is
    in brackets, and "soundtrack"."""
    t = re.sub(r"\(.*?\)|\[.*?\]|\{.*?\}", " ", folder.replace("_", " "))
    t = re.sub(r"\s+", " ", t).strip()
    t = TAIL.sub("", LEAD.sub("", t)).strip(" -–—.,")
    return t or folder


def _discs(tracks: list[dict], album_of) -> tuple[list[str], list[dict]]:
    """The library's albums by folder, and their discs: each disc, and an
    album of several as one too."""
    by_album = defaultdict(lambda: defaultdict(list))
    for t in tracks:
        by_album[album_of(t["path"])][t.get("disc") or 1].append(t)
    names, out = list(by_album), []
    for n, name in enumerate(names):
        discs = list(by_album[name].values())
        box = [t for d in discs for t in d]
        for d in [*discs, box] if len(discs) > 1 else discs:
            out.append({"album": n, "list": d, "keys": {t["key"] for t in d} - {""}})
    return names, out


def _in_step(a: list[dict], b: list[dict]) -> list[tuple[int, int]]:
    """The most tracks of both that follow each other with the same lengths."""
    best = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
    for i in range(len(a) - 1, -1, -1):
        for j in range(len(b) - 1, -1, -1):
            same = abs(a[i]["seconds"] - b[j]["seconds"]) <= NEAR
            best[i][j] = max(best[i + 1][j], best[i][j + 1], best[i + 1][j + 1] + 1 if same else 0)
    out, i, j = [], 0, 0
    while i < len(a) and j < len(b):
        if best[i][j] == best[i + 1][j]:
            i += 1
        elif best[i][j] == best[i][j + 1]:
            j += 1
        else:
            out.append((i, j))
            i, j = i + 1, j + 1
    return out


def _shared(x: dict, y: dict) -> list[tuple[int, int]]:
    """The tracks of a disc that a disc of the library has; none when it is
    not the same album."""
    a, b = x["list"], y["list"]
    few, many = sorted((len(a), len(b)))
    if few < copies.HALF * many:
        return []
    if len(x["keys"] & y["keys"]) >= copies.MOST * few:
        pairs = copies.align(a, b)
        if len(pairs) >= copies.MOST * few:
            return pairs
    if few >= SHORT:
        pairs = _in_step(a, b)
        return pairs if len(pairs) >= RUN * few else []
    same = few == many >= 3 and all(abs(t["seconds"] - u["seconds"]) <= CLOSE for t, u in zip(a, b, strict=True))
    return [(i, i) for i in range(few)] if same else []


def there(releases: list[dict], tracks: list[dict], album_of, stopping=lambda: False) -> tuple[list[str], dict]:
    """The library's album folders that hold an album of the releases, and for
    each track found there, by id(): the numbers of those folders and whether
    losslessly."""
    names, shelf = _discs(tracks, album_of)
    lengths = sorted((t["seconds"], n) for n, d in enumerate(shelf) for t in d["list"])
    seconds, by_key = [s for s, _ in lengths], defaultdict(set)
    for n, d in enumerate(shelf):
        for k in d["keys"]:
            by_key[k].add(n)
    found = defaultdict(set)
    for d in copies.discs(releases):
        if stopping():
            raise tasks.Interrupted()
        near = Counter()
        for t in d["list"]:
            at = bisect_left(seconds, t["seconds"] - NEAR), bisect_right(seconds, t["seconds"] + NEAR)
            near.update({n for _, n in lengths[slice(*at)]} | by_key.get(t["key"], set()))
        for n, hits in near.items():
            if hits < copies.MOST * min(len(d["list"]), len(shelf[n]["list"])):
                continue
            for i, j in _shared(d, shelf[n]):
                found[id(d["list"][i])].add((shelf[n]["album"], shelf[n]["list"][j]["lossless"]))
    used = sorted({n for hits in found.values() for n, _ in hits})
    new = {n: i for i, n in enumerate(used)}
    return [names[n] for n in used], {t: {(new[n], ll) for n, ll in hits} for t, hits in found.items()}
