"""Discs onto media: a multi-disc rip is matched to a release disc by disc,
never file by file across the whole release.

Why: given a whole release, a matcher may put any file on any medium. Box
sets repeat their songs on vinyl, live and DVD media at near-equal lengths,
so a box's files end up scattered over media they were never on. Here each
disc folder is mapped to exactly one medium, by its track count and every
track's length; anything that fits no medium, or fits more than one equally,
is refused rather than forced.

Also here: the check that a disc's track numbers came out whole after an
import (the scramble check), and the file counts every import must keep
(as many files out of a folder as went in, at folder, album and disc level).

Everything is pure: folders are `Folder` trees, a release's media are
dicts shaped like MusicBrainz' (`position`, `format`, `tracks` with `length`
in milliseconds), and track lengths come from a `lengths_of(file)` callable.
"""

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from itertools import permutations

# "CD 2", "(Disc 3 of 5)", "диск 1", "_cd02"
DISC_MARK = re.compile(r"[\s\-_.,]*[\[(]?\s*(cd|disc|disk|диск)\s*[-_.]?\s*(\d+)\s*(of\s*\d+)?\s*[\])]?", re.I)
# media a rip is more likely to come from than the vinyl or other copies of a box
PREFERRED_FORMATS = ("CD", "DVD", "Digital", "SHM", "Enhanced")
TOLERANCE_SECONDS = 5

Lengths = Callable[[str], float]


@dataclass
class Folder:
    """A folder of a rip: its own audio files (in name order) and its
    subfolders (in name order). `path` identifies it; `files` are whatever
    keys `lengths_of` understands."""

    path: str
    files: list[str] = field(default_factory=list)
    subs: list["Folder"] = field(default_factory=list)

    @property
    def name(self) -> str:
        return self.path.rstrip("/").rsplit("/", 1)[-1]

    def audio(self) -> list[str]:
        """Every audio file under it: its own first, then each subfolder's, in name order."""
        return self.files + [f for s in self.subs for f in s.audio()]

    def walk(self) -> Iterable["Folder"]:
        yield self
        for s in self.subs:
            yield from s.walk()


def track_length(track: dict) -> float:
    """A MusicBrainz track's length in seconds; 0 when it has none."""
    ms = track.get("length") or (track.get("recording") or {}).get("length") or 0
    return ms / 1000


def disc_fits(lengths: list[float], medium: dict, tol: float = TOLERANCE_SECONDS) -> float | None:
    """Seconds off in all when `lengths` is this medium, else None.

    Every track must be within `tol` seconds or 1 % of its length, whichever
    is larger: a remaster's 50-minute pieces differ by 5-20 s. The last of
    several tracks gets twice `tol`: a disc's closing silence is counted in
    one rip or listing and not in another. A length the
    release lacks counts neither for nor against; a medium with no lengths at
    all fits on the count alone, behind any medium whose lengths agree."""
    tracks = medium.get("tracks") or []
    if len(tracks) != len(lengths):
        return None
    off, known = 0.0, 0
    for n, (got, t) in enumerate(zip(lengths, tracks, strict=True), 1):
        want = track_length(t)
        if not want:
            continue
        allowed = 2 * tol if n == len(tracks) > 1 else tol
        if abs(got - want) > max(allowed, want / 100):
            return None
        off, known = off + abs(got - want), known + 1
    return off if known else 10.0**6


def disc_number(name: str) -> int | None:
    """The disc number a folder's name gives: "CD 2", "Disc 3 of 5", or a
    leading number ("02 - Live")."""
    marks = [int(m.group(2)) for m in DISC_MARK.finditer(name)]
    if marks:
        return marks[-1]
    m = re.findall(r"^\D{0,6}(\d+)", name)
    return int(m[0]) if m else None


def disc_folders(folder: Folder) -> list[Folder]:
    """The folder's discs: each subfolder holding audio is one disc, when
    there are two or more and no audio lies loose beside them; else []."""
    discs = [s for s in folder.subs if s.audio()]
    return discs if len(discs) > 1 and not folder.files else []


def _preferred(medium: dict) -> bool:
    return (medium.get("format") or "").startswith(PREFERRED_FORMATS)


def map_groups(
    groups: list[tuple[str, str, list[list[str]]]], media: list[dict], lengths_of: Lengths
) -> dict[str, tuple[int, list[str]]] | str:
    """groups: [(key, name, [orders of its files])], one disc each.

    Returns {key: (medium position, files in medium order)}, each group on a
    medium of its own, or a reason it does not fit. A group fits a medium
    when one of its orders has as many tracks, each within the tolerance.
    On a tie, the disc number in the group's name wins, then a CD or DVD
    over vinyl, then the smaller total difference. A group whose every
    fitting medium is taken by another group is refused."""
    options: dict[str, list] = {}
    names = {key: name for key, name, _ in groups}
    for key, name, orders in groups:
        mark = disc_number(name)
        fits = []
        for files in orders:
            lens = [lengths_of(f) for f in files]
            for m in media:
                off = disc_fits(lens, m)
                if off is not None:
                    rank = (0 if mark == m["position"] else 1, 0 if _preferred(m) else 1, off)
                    fits.append((rank, m["position"], files))
        if not fits:
            n = len(orders[0]) if orders else 0
            return f"{name}: no medium of the release has its {n} tracks"
        options[key] = sorted(fits, key=lambda x: x[0])
    taken: set[int] = set()
    out: dict[str, tuple[int, list[str]]] = {}
    # the most constrained group chooses first
    for key in sorted(options, key=lambda k: len(options[k])):
        pick = next((o for o in options[key] if o[1] not in taken), None)
        if pick is None:
            return f"{names[key]}: its medium is taken by another disc"
        taken.add(pick[1])
        out[key] = (pick[1], pick[2])
    return out


def map_sequence(files: list[str], media: list[dict], lengths_of: Lengths) -> list[tuple[int, list[str]]] | str:
    """All the discs in one run of files (one folder): the files, in order,
    onto the media in order, skipping a medium the rip lacks (a DVD, the
    vinyl of a box). [(medium position, files)] or a reason."""
    lens = [lengths_of(f) for f in files]
    ordered = sorted(media, key=lambda m: m["position"])

    def go(i: int, j: int) -> list[tuple[int, list[str]]] | None:
        if i == len(files):
            return []
        for k in range(j, len(ordered)):
            n = len(ordered[k].get("tracks") or [])
            if n and disc_fits(lens[i : i + n], ordered[k]) is not None:
                rest = go(i + n, k + 1)
                if rest is not None:
                    return [(ordered[k]["position"], files[i : i + n])] + rest
        return None

    out = go(0, 0)
    return out if out is not None else f"its {len(files)} tracks, in order, fit no run of the release's media"


def map_discs(discs: list[Folder], media: list[dict], lengths_of: Lengths) -> dict[str, tuple[int, list[str]]] | str:
    """{disc folder path: (medium position, files)} for a rip in disc
    folders, or a reason.

    A disc folder with subfolders is tried in every order of them (at most
    four): a DVD ripped as two subfolders may hold its parts in either
    order. A folder that fits no medium as one disc is not one: its folders
    that hold audio are tried as the discs instead (a box of boxes, nested
    two levels down). A folder that fits stays whole."""
    groups = []
    for d in discs:
        if len(d.subs) <= 4:
            orders = [d.files + [f for s in perm for f in s.audio()] for perm in permutations(d.subs)]
        else:
            orders = [d.audio()]
        groups.append((d.path, d.name, orders))

    def fits_alone(orders: list[list[str]]) -> bool:
        return any(disc_fits([lengths_of(f) for f in files], m) is not None for files in orders for m in media)

    final = []
    by_path = {d.path: d for d in discs}
    for key, name, orders in groups:
        if fits_alone(orders):
            final.append((key, name, orders))
            continue
        holders = sorted((f for f in by_path[key].walk() if f.files), key=lambda f: f.path)
        if len(holders) > 1:
            final += [(h.path, h.name, [h.files]) for h in holders]
        else:
            final.append((key, name, orders))
    return map_groups(final, media, lengths_of)


# --- after an import ---------------------------------------------------------


def scramble_check(items: list[tuple[int, int]], missing: Iterable[tuple[int, int]] = ()) -> list[str]:
    """Problems with an imported album's track numbers; [] when whole.

    items: (disc, track) of every track the album holds. beets numbers
    tracks on across discs (disc 2 may hold 13..24), so each disc's numbers
    are taken as a run: it must have no holes and no repeats, and the discs
    must have no gaps. Lengths cannot tell a scrambled box: it repeats the
    same songs at near-equal lengths.

    missing: (disc, position within that disc) of tracks the release has
    and the rip lacks, as the medium mapping found them; their holes are
    expected, not scrambled."""
    problems = []
    by_disc: dict[int, list[int]] = {}
    for disc, track in items:
        by_disc.setdefault(disc or 1, []).append(track)
    allowed: dict[int, set[int]] = {}
    for disc, pos in missing:
        allowed.setdefault(disc or 1, set()).add(pos)
    discs = sorted(by_disc)
    if not discs:
        return problems
    for gap in range(discs[0], discs[-1] + 1):
        if gap not in by_disc and gap not in allowed:
            problems.append(f"disc {gap} is missing")
    # numbered on across discs when every disc starts after the one before ends
    running = all(min(by_disc[b]) > max(by_disc[a]) for a, b in zip(discs, discs[1:], strict=False))
    offset = 0
    for disc in discs:
        nums = by_disc[disc]
        dups = sorted({n for n in nums if nums.count(n) > 1})
        if dups:
            problems.append(f"disc {disc}: track numbers repeat: {', '.join(map(str, dups))}")
        positions = {n - offset for n in nums} if running else set(nums)
        expected = allowed.get(disc, set())
        holes = [p for p in range(1, max(positions) + 1) if p not in positions and p not in expected]
        if holes:
            problems.append(f"disc {disc}: holes at positions {', '.join(map(str, holes))}")
        if running:
            offset += max(max(positions), max(expected, default=0))
    return problems


@dataclass
class Counts:
    """What an import's file counts were, for rule 14.

    before: audio files in each source folder just before the import, after
    the steps meant to change that number (an image split, ALAC twins).
    moved: files the move log shows leaving each source folder.
    left: audio files still in each source folder afterwards.
    album_before / album_after: the album's track count before and after
    (album_before is 0 for a new album).
    landed: for each disc folder, the medium positions its files landed on,
    with how many; expected: the medium each disc folder was mapped to.
    """

    before: dict[str, int]
    moved: dict[str, int]
    left: dict[str, int]
    album_before: int
    album_after: int
    landed: dict[str, dict[int, int]] = field(default_factory=dict)
    expected: dict[str, int] = field(default_factory=dict)


def count_check(c: Counts) -> list[str]:
    """As many files out as in: problems at folder, album and disc level;
    [] when the import kept every count. Files are counted, not the
    release's tracks, so a release with tracks the rip lacks still passes."""
    problems = []
    for folder, n in sorted(c.before.items()):
        out = c.moved.get(folder, 0)
        if out != n:
            problems.append(f"folder {folder}: {n} files before, {out} moved out")
        if c.left.get(folder, 0):
            problems.append(f"folder {folder}: {c.left[folder]} files left behind")
    total = sum(c.before.values())
    grew = c.album_after - c.album_before
    if grew != total:
        problems.append(f"album: {total} files imported, the album grew by {grew}")
    for folder, medium in sorted(c.expected.items()):
        landed = c.landed.get(folder, {})
        want = c.before.get(folder, 0)
        if landed != {medium: want}:
            spread = ", ".join(f"medium {m}: {k}" for m, k in sorted(landed.items())) or "nothing"
            problems.append(f"disc {folder}: {want} files for medium {medium}, landed {spread}")
    return problems
