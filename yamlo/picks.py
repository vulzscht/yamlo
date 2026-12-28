"""Picks: the releases picked on review cards, imported; and an import taken
back (undo) or done again (reimport).

Task kind `import-picks`, arguments {"albums": [card ids]}, or {} for every
card whose status is `picked`. A pick of kind `skip` is never imported.
Options: plugins (beets' plugins, as the artist task), sets (extra fields
set on every imported item).

The task holds the work dir's lock (the artist loop moves files in the same
folders). Each card gets one row in `results` and its status recomputed; a
card that fails does not stop the others. Between cards the task stops when
a person asked for a stop; resumed, it goes on with the cards this task has
no result for.

By the pick's kind:
  release   a MusicBrainz release. Already in beets' library and not an
            upgrade: `double` (unless the task has `keep_double`: a person
            kept this copy on the Doubles page, so the card is taken though
            refused before, and beets runs with the doubles guard off,
            overlay `kept`). A rip in disc folders, or a release of
            several media, is matched medium by medium (`media.map_discs`,
            `map_sequence`), tagged from those media and imported as it is,
            its cover then fetched (beets looks for none on the web in an
            as-is import); otherwise `beet import --search-id` with the picked overlay.
  discogs   a Discogs release (needs a token), its tags written, then as it is
  bandcamp  a Bandcamp album page (its embedded album data), the same way
  manual    a person's details as JSON (inline, or a file's path): artist,
            album, date, label, catno, country, media, comment, tracks
            [{title, artist?, seconds?}] in file order; the same way
An as-is import needs as many tracks as audio files, each within 5 s where
a length is given, no hard-linked file, and the audio hash unchanged by the
tag write (`write.guarded`).

Sibling folders picked as one release ("X (CD1)", "X (CD2)") are discs of
one album: they move into X/CD1, X/CD2 first (gathered.tsv), and back when
nothing was imported.

Every import runs with -I (a decided pick is never skipped by beets'
history), and is checked after: the files beets moved since the run, each
traced back (gather, parked.tsv) to its manifest row and verified; rule 14
(as many files out as in, at folder, album and disc level). beet exiting
non-zero: `failed`; nothing moved: `not-taken` (or `double`, when the
doubles guard refused it); any problem, a file left in the folder included:
`problems`; else `imported`. A folder no longer there: `gone`.

`undo` takes an imported pick back from the move log: the tracks, `rip/*`,
`artwork/*` and the cover go back into the inbox folder, under their old
names (the cover as `cover.<ext>`, so the next import takes it again, unless
the folder has a cover-named image of its own); it refuses unknown files in the album folder, a destination that
exists, a hard-linked file. Nothing is deleted: the album folders it
emptied go, and the `beet remove` that drops the album from beets'
database is returned for a person to run. `reimport` is an undo (when the
card is imported) and then the import again, once beets no longer lists the
undone album.
"""

import csv
import html
import json
import logging
import os
import re
import shlex
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from types import SimpleNamespace

from . import db, gains, library, links, navidrome, review, tasks
from . import library_files as lf
from .beets import PLUGINS
from .media import DISC_MARK, Counts, Folder, count_check, disc_folders, map_discs, map_sequence, scramble_check
from .net import Client, NetError, discogs_release, musicbrainz
from .pipeline import Locked, Stop, audio_count, lock, lock_holder, make_beets, work_dir
from .spares import Sweep
from .text import AUDIO_EXTS, IMAGE_EXTS, ext_of, junk_name
from .wholes import parts
from .write import WriteRefused, guarded

log = logging.getLogger("yamlo.picks")

KIND = "import-picks"
IMPORTED = ("imported", "problems")
# a card in one of these is not imported again (undo it first)
DONE = ("imported", "problems", "double")
TOLERANCE = 5
COUNTRIES = {"Russia": "RU", "Ukraine": "UA", "Belarus": "BY", "US": "US", "UK": "GB", "Germany": "DE",
             "Japan": "JP", "France": "FR", "Canada": "CA", "Europe": "XE", "Worldwide": "XW"}  # fmt: skip
DISCOGS_MEDIA = {"File": "Digital Media", "CD": "CD", "Vinyl": "Vinyl", "Cassette": "Cassette"}


# words in an image's name that make the tagger's cover search take it as
# the album's cover (its cover_names)
COVER_WORDS = ("cover", "front", "folder", "album", "art")


def _names_at(folder: str) -> list[str]:
    try:
        return [n for n in os.listdir(folder) if os.path.isfile(os.path.join(folder, n))]
    except FileNotFoundError:
        return []


class UndoRefused(Exception):
    """The undo would break something; nothing was moved. The message says what."""


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def under(path: str, folder: str) -> bool:
    return path == folder or path.startswith(folder.rstrip(os.sep) + os.sep)


def read_tsv(path: str) -> list[list[str]]:
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as fh:
        return [r for r in csv.reader(fh, delimiter="\t") if r]


def append_tsv(path: str, rows: list[list]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="") as fh:
        csv.writer(fh, delimiter="\t").writerows(rows)


def _audio(name: str) -> bool:
    return ext_of(name) in AUDIO_EXTS and not junk_name(name) and not name.startswith(".")


def audio_files(folder: str) -> list[str]:
    """Every audio file under the folder, in name order, folder by folder."""
    out = []
    for dp, dns, fns in os.walk(folder):
        dns[:] = sorted(d for d in dns if not d.startswith((".", "@")))
        out += [os.path.join(dp, f) for f in sorted(fns) if _audio(f)]
    return out


def tree(path: str) -> Folder:
    """The folder as `media.Folder`: its own audio files and its subfolders, in name order."""
    files, subs = [], []
    for e in sorted(os.scandir(path), key=lambda e: e.name):
        if e.is_dir() and not e.name.startswith((".", "@")):
            subs.append(tree(e.path))
        elif e.is_file() and _audio(e.name):
            files.append(e.path)
    return Folder(path, files, subs)


def leaves(folder: str) -> list[str]:
    """The folders under `folder` (itself included) that hold audio."""
    return [dp for dp, _, fns in os.walk(folder) if any(_audio(f) for f in fns)]


def makedirs_as(path: str) -> None:
    """mkdir -p, each new folder owned like its nearest existing parent
    (rule 11: a run as root creates nothing the service user cannot move)."""
    todo = []
    p = path
    while not os.path.exists(p):
        todo.append(p)
        p = os.path.dirname(p)
    st = os.stat(p)
    for d in reversed(todo):
        os.mkdir(d)
        if os.getuid() == 0:
            os.chown(d, st.st_uid, st.st_gid)


# --- where a card's state lives ---------------------------------------------------


@dataclass
class Place:
    """An artist's state folder in the work dir: <work>/<artist>/ with
    parked.tsv, gathered.tsv, and beets/ (moves, manifest, logs)."""

    artist: str
    out: str

    @property
    def bdir(self) -> str:
        return os.path.join(self.out, "beets")

    @property
    def moves(self) -> str:
        return os.path.join(self.bdir, "moves.tsv")

    @property
    def manifest(self) -> str:
        return os.path.join(self.bdir, "manifest.tsv")

    @property
    def doubles(self) -> str:
        return os.path.join(self.bdir, "doubles-refused.tsv")

    @property
    def parked(self) -> str:
        return os.path.join(self.out, "parked.tsv")

    @property
    def gathered(self) -> str:
        return os.path.join(self.out, "gathered.tsv")

    def logs(self) -> dict[str, str]:
        return {"movelog": self.moves, "ambiguous": os.path.join(self.bdir, "ambiguous.tsv"), "doubles": self.doubles}


def place(settings, card) -> Place:
    """The card's artist: the first folder of its path under the inbox, or
    the card's artist folder."""
    folder = card["folder"]
    artist = ""
    if settings.inbox_dir and under(folder, str(settings.inbox_dir)):
        artist = os.path.relpath(folder, str(settings.inbox_dir)).split(os.sep)[0]
    artist = artist if artist not in ("", ".") else (card["artist_folder"] or "")
    if not artist:
        raise ValueError("the folder is not in the inbox and the card names no artist")
    return Place(artist, os.path.join(work_dir(settings), artist))


# --- tracing a file back to its manifest row ------------------------------------------


def gathers(pl: Place) -> list[tuple[str, str]]:
    """Every (new, old) folder pair a gather moved, the latest first."""
    return [(r[2], r[3]) for r in read_tsv(pl.gathered) if len(r) >= 4 and r[1] == "gather"][::-1]


def ungather(path: str, chain: list[tuple[str, str]]) -> str:
    """Where a file was before gathers moved its folder, through every
    gather in turn (a box gathered again after a partial import)."""
    for _ in range(len(chain) + 1):
        for new, old in chain:
            if under(path, new):
                path = old + path[len(new) :]
                break
        else:
            return path
    return path


def original(path: str, parked: list[list[str]]) -> str:
    """The path a parked file had when the manifest was taken."""
    for r in parked:
        if len(r) >= 4 and r[1] == "album" and under(path, r[3]):
            return r[2] + path[len(r[3]) :]
    return path


# --- gather -----------------------------------------------------------------------------


def disc_mark(name: str) -> int | None:
    m = list(DISC_MARK.finditer(name))
    return int(m[-1].group(2)) if m else None


def gather(group: list[str], pl: Place) -> tuple[str, list[tuple[str, str]]]:
    """Sibling folders picked as one release are discs of one album: moved
    into one folder (X/CD1, X/CD2) so beets imports them as one. Returns
    (album folder, [(new, old)])."""
    group = sorted(group, key=lambda f: [int(m.group(2)) for m in DISC_MARK.finditer(os.path.basename(f))] or [0])
    first = os.path.basename(group[0])
    name = DISC_MARK.sub("", first).strip(" -_.") or first + " (all discs)"
    album = os.path.join(os.path.dirname(group[0]), name)
    if os.path.exists(album) and os.listdir(album):
        album += " (all discs)"
    if os.path.exists(album) and os.listdir(album):
        raise FileExistsError("the folder to gather the discs into exists")
    makedirs_as(album)
    back = []
    for n, f in enumerate(group, 1):
        mark = disc_mark(os.path.basename(f))
        dst = os.path.join(album, f"CD{mark if mark is not None else n}")
        if os.path.exists(dst):
            dst = os.path.join(album, f"CD{n}")
        os.rename(f, dst)
        back.append((dst, f))
    append_tsv(pl.gathered, [[now(), "gather", new, old] for new, old in back])
    return album, back


def put_back(back: list[tuple[str, str]], pl: Place) -> int:
    """Gathered disc folders back under their old names (those still there,
    whose old name is free); the album folder goes when that empties it."""
    n = 0
    for new, old in back:
        if os.path.isdir(new) and not os.path.exists(old):
            os.rename(new, old)
            append_tsv(pl.gathered, [[now(), "ungather", new, old]])
            n += 1
    albums = {os.path.dirname(new) for new, _ in back}
    for a in albums:
        if os.path.isdir(a) and not os.listdir(a):
            os.rmdir(a)
    return n


# --- the run's context -------------------------------------------------------------------


@dataclass
class Ctx:
    conn: object
    settings: object
    beets: object
    task_id: int | None = None
    sets: dict | None = None
    client: Client | None = None
    # a person kept this copy of a release the library has (the Doubles
    # page): the doubles guard is off for the import
    keep_double: bool = False

    def net(self) -> Client:
        if self.client is None:
            self.client = Client(self.settings.user_agent)
        return self.client


def beet_remove(beets, album: str) -> str:
    """The command a person runs to drop an album taken back from beets'
    database (the files stay where they are)."""
    return f"BEETSDIR={shlex.quote(beets.config_dir)} beet remove -f {shlex.quote('path:' + album)}"


def prior_albums(pl: Place, folders: list[str]) -> set[str]:
    """The album folders earlier imports of these folders moved files into."""
    chain = gathers(pl)
    out = set()
    for r in read_tsv(pl.moves):
        if len(r) < 4:
            continue
        o = ungather(r[2], chain)
        if any(under(r[2], f) or under(o, f) for f in folders):
            out.add(os.path.dirname(r[3]))
    return out


def stale(beets, albums: set[str]) -> list[tuple[str, int]]:
    """(album folder, tracks) beets still lists whose files are not there:
    an import taken back before its `beet remove` ran."""
    out = []
    for a in sorted(albums):
        r = beets.run(["ls", "-f", "$path", f"path:{a}"])
        gone = [p for p in r.stdout.splitlines() if p.strip() and not os.path.exists(p)]
        if gone:
            out.append((a, len(gone)))
    return out


# --- the import and the check after it -----------------------------------------------------


def _say(pl: Place, lines: list[str]) -> None:
    path = os.path.join(pl.bdir, f"picks-{datetime.now(UTC):%Y%m%d}.log")
    os.makedirs(pl.bdir, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("".join(f"{line}\n" for line in lines))


def run_import(ctx: Ctx, pl: Place, folder: str, picked: str, back=(), search_id: str | None = None,
               as_is: bool = False, sets: dict | None = None, expected: dict | None = None,
               missing=(), scramble: str | None = None, cover: bool = False) -> tuple[str, int, str]:  # fmt: skip
    """`beet import -q -I` of the folder with the picked overlay, then the
    check. cover: a cover is fetched when the import set none (before the
    check, which so covers the files it is embedded into). as_is: the
    levelling beets worked out goes into the files (gains.py)."""
    Sweep(ctx.conn, ctx.settings, pl.artist, folder, pl.out).alac(tree=True)
    before = {d: audio_count(d) for d in leaves(folder)}
    moves_before, doubles_before = len(read_tsv(pl.moves)), len(read_tsv(pl.doubles))
    logfile = os.path.join(pl.bdir, f"import-picked-{datetime.now(UTC):%Y%m%d}.log")
    flat = any(d != folder for d in before)
    allsets = {"picked": picked, "wave_folder": pl.artist, **(ctx.sets or {}), **(sets or {})}
    os.makedirs(pl.bdir, exist_ok=True)
    overlay = "kept" if ctx.keep_double else "picked"
    r = ctx.beets.import_folders([folder], overlay=overlay, logs=pl.logs(), sets=allsets,
                                 search_ids=[search_id] if search_id else [], as_is=as_is, flat=flat,
                                 decided=True, log_file=logfile)  # fmt: skip
    _say(pl, [f"[{now()}] import {folder} ({picked}){' as is' if as_is else ''}", *(r.stdout + r.stderr).splitlines()])
    note = fetch_cover(ctx, pl, folder, moves_before) if cover and r.returncode == 0 else ""
    if as_is and r.returncode == 0:
        moved = [x[3] for x in read_tsv(pl.moves)[moves_before:] if len(x) >= 4 and under(x[2], folder)]
        n, refused = gains.save(ctx.beets, moved, _writer(pl, ctx.task_id))
        _say(pl, [f"[{now()}] levelling: written into {n} of {len(moved)} files", *refused])
    status, n, detail = after_import(pl, folder, r.returncode, moves_before, doubles_before, before, back, logfile,
                                     expected, missing, scramble, ctx.beets)  # fmt: skip
    return status, n, f"{detail}; {note}" if note else detail


def fetch_cover(ctx: Ctx, pl: Place, folder: str, moves_before: int) -> str:
    """The cover of the album the folder was just imported as: beets'
    fetchart, by the release's id, embedded as an import's is. An album that
    has one keeps it. What to say of it; never a reason for the import to
    fail."""
    if "fetchart" not in (PLUGINS if ctx.beets.plugins is None else ctx.beets.plugins):
        return ""
    dirs = {os.path.dirname(r[3]) for r in read_tsv(pl.moves)[moves_before:] if len(r) >= 4 and under(r[2], folder)}
    ids = set()
    for d in dirs:
        ids |= set(ctx.beets.run(["ls", "-f", "$album_id", f"path:{d}"]).stdout.split())
    if len(ids) != 1:
        return ""
    query = f"id:{ids.pop()}"
    r = ctx.beets.run(["fetchart", "-q", query], timeout=600)
    _say(pl, [f"[{now()}] fetchart {query}", *(r.stdout + r.stderr).splitlines()])
    art = ctx.beets.run(["ls", "-a", "-f", "$artpath", query]).stdout.strip()
    return "" if art and os.path.isfile(art) else "no cover found (see Covers)"


def after_import(pl: Place, folder: str, rc: int, moves_before: int, doubles_before: int, before: dict[str, int],
                 back=(), logfile: str = "", expected: dict | None = None, missing=(), scramble: str | None = None,
                 beets=None) -> tuple[str, int, str]:  # fmt: skip
    """The import's result: (status, files moved, detail)."""
    rows = read_tsv(pl.moves)[moves_before:]
    pairs = [(r[2], r[3]) for r in rows if len(r) >= 4 and under(r[2], folder)]
    if rc != 0:
        return "failed", len(pairs), f"beet exited {rc}"
    if not pairs:
        refused = [r for r in read_tsv(pl.doubles)[doubles_before:]
                   if len(r) > 6 and any(under(p, folder) or under(folder, p) for p in r[1].split("; "))]  # fmt: skip
        if refused:
            r = refused[-1]
            return "double", 0, f"already in the library: {r[5]} ({r[7] if len(r) > 7 else '?'} here)"
        return "not-taken", 0, f"beets did not take it (see {os.path.basename(logfile) or 'its log'})"
    man = lf.read_manifest(pl.manifest) if os.path.exists(pl.manifest) else {}
    parked = read_tsv(pl.parked)
    chain = list(back) + gathers(pl)
    problems = []
    for src, dst in pairs:
        o = original(ungather(src, chain), parked)
        p = lf.check_one(src, dst, *man.get(o, (None, None)))
        if p:
            problems.append(f"{os.path.basename(dst)}: {'; '.join(p)}")
    problems += rule14(pairs, before, expected)
    albums = {os.path.dirname(d) for _, d in pairs}
    if scramble and beets is not None and len(albums) == 1:
        album = next(iter(albums))
        r = beets.run(["ls", "-f", "$disc $track", f"path:{album}"])
        nums = [tuple(int(x) for x in line.split()) for line in r.stdout.splitlines()
                if len(line.split()) == 2 and all(x.isdigit() for x in line.split())]  # fmt: skip
        found = scramble_check(nums, missing)
        problems += [p for p in found if scramble == "full" or "repeat" in p]
    # artwork, logs and cues filetote left behind
    lf.extras(pl.moves, [folder], os.path.join(pl.bdir, "extras.tsv"))
    if problems:
        return "problems", len(pairs), "; ".join(problems)[:600]
    return "imported", len(pairs), f"{len(pairs)} verified"


def rule14(pairs: list[tuple[str, str]], before: dict[str, int], expected: dict | None = None) -> list[str]:
    """As many files out as in: each folder moved out what it held and holds
    no audio now; the album grew by as many; each disc landed whole on its
    medium."""
    moved = Counter(os.path.dirname(s) for s, _ in pairs)
    albums = {os.path.dirname(d) for _, d in pairs}
    problems = []
    if len(albums) > 1:
        problems.append(f"the files went to {len(albums)} album folders")
    present = sum(audio_count(a) for a in albums)
    others = present - sum(os.path.exists(d) for _, d in pairs)
    folders = set(before) | set(moved)
    c = Counts(before={f: before.get(f, 0) for f in folders}, moved={f: moved[f] for f in folders},
               left={f: audio_count(f) for f in folders}, album_before=others, album_after=present)  # fmt: skip
    problems += count_check(c)
    if expected:
        dst_of = dict(pairs)
        for key, (pos, files) in sorted(expected.items(), key=lambda x: x[1][0]):
            landed = Counter(_disc_of(dst_of[f]) for f in files if f in dst_of)
            if landed != Counter({pos: len(files)}):
                spread = ", ".join(f"medium {m}: {k}" for m, k in sorted(landed.items(), key=lambda x: x[0] or 0))
                problems.append(f"disc {os.path.basename(key)}: {len(files)} files for medium {pos}, landed "
                                f"{spread or 'nothing'}")  # fmt: skip
    return problems


def _disc_of(path: str) -> int | None:
    from mediafile import MediaFile

    try:
        return MediaFile(path).disc
    except Exception:  # noqa: BLE001 -- unreadable: counted as no disc
        return None


# --- tags written before an as-is import ---------------------------------------------------


def _writer(pl: Place, task_id: int | None):
    def logit(ev: dict) -> None:
        append_tsv(os.path.join(pl.out, "tag-writes.tsv"), [[ev["time"], task_id or "", ev["path"], ev["hash"]]])

    return logit


def write_all(pl: Place, task_id: int | None, plan: list[tuple[str, dict]]) -> tuple[str, str] | None:
    """Every file's tags through the guarded write; None, or (status, why)."""
    from mediafile import MediaFile

    linked = [f for f, _ in plan if os.stat(f).st_nlink > 1]
    if linked:
        return "not-taken", f"{os.path.basename(linked[0])} is hard-linked: tags not written"

    def change(fields):
        def go(path):
            m = MediaFile(path)
            for k, v in fields.items():
                setattr(m, k, v)
            m.save()

        return go

    logit = _writer(pl, task_id)
    for f, fields in plan:
        try:
            guarded(f, change(fields), logit)
        except WriteRefused as e:
            if str(e) == "hard-linked":
                return "not-taken", f"{os.path.basename(f)} is hard-linked: tags not written"
            return "failed", f"the tag write to {os.path.basename(f)} was refused ({e}); the file is as it was"
    return None


def _ymd(date) -> list[int | None]:
    ymd = [int(x) for x in re.findall(r"\d+", str(date or ""))[:3] if int(x)] + [0, 0, 0]
    return [ymd[0] or None, ymd[1] or None, ymd[2] or None]


ORIGINAL = ("original_year", "original_month", "original_day")


def original_ymd(info: dict, has: list[tuple]) -> tuple:
    """The album's own date (its folder is named by the year), from a
    release's details: the one they give, else the one every file has
    already (`has`), else the release's."""
    told = _ymd(info.get("original_date"))
    if told[0]:
        return tuple(told)
    if len(set(has)) == 1 and has[0][0]:
        return has[0]
    return tuple(_ymd(info.get("date")))


def asis_import(ctx: Ctx, pl: Place, folder: str, info: dict, picked: str, back=(),
                sets: dict | None = None) -> tuple[str, int, str]:  # fmt: skip
    """The release's details written into the files, then the folder
    imported as it is. info: artist, album, date, original_date, label, catno,
    country, media, comment, tracks [{title, artist?, seconds?}] in file order."""
    from mediafile import MediaFile

    tracks = info.get("tracks") or []
    files = audio_files(folder)
    if len(files) != len(tracks):
        return "not-taken", 0, f"the release lists {len(tracks)} tracks, the folder has {len(files)} audio files"
    media = [MediaFile(f) for f in files]
    lengths = [m.length or 0 for m in media]
    bad = [f"{n}: {os.path.basename(f)} is {got:.0f}s, {t.get('title')} {t['seconds']:.0f}s"
           for n, (f, got, t) in enumerate(zip(files, lengths, tracks, strict=True), 1)
           if t.get("seconds") is not None and abs(got - float(t["seconds"])) > TOLERANCE]  # fmt: skip
    if bad:
        return "not-taken", 0, "lengths differ from the release: " + "; ".join(bad[:5])
    artists = {t.get("artist") or info.get("artist") or "" for t in tracks}
    albumartist = info.get("artist") or (artists.pop() if len(artists) == 1 else "Various Artists")
    year, month, day = _ymd(info.get("date"))
    original = original_ymd(info, [tuple(getattr(m, k) for k in ORIGINAL) for m in media])
    plan = []
    for n, (f, t) in enumerate(zip(files, tracks, strict=True), 1):
        fields = {"title": t.get("title"), "artist": t.get("artist") or info.get("artist") or albumartist,
                  "albumartist": albumartist, "album": info.get("album"), "track": n, "tracktotal": len(tracks),
                  "disc": 1, "disctotal": 1, "year": year, "month": month, "day": day,
                  **(dict(zip(ORIGINAL, original, strict=True)) if original[0] else {}),
                  "comp": albumartist == "Various Artists"}  # fmt: skip
        for field, key in (("label", "label"), ("catalognum", "catno"), ("country", "country"),
                           ("media", "media"), ("comments", "comment")):  # fmt: skip
            if info.get(key):
                fields[field] = info[key]
        plan.append((f, fields))
    refused = write_all(pl, ctx.task_id, plan)
    if refused:
        return refused[0], 0, refused[1]
    return run_import(ctx, pl, folder, picked, back, as_is=True, sets=sets)


# --- MusicBrainz: a release, and a rip of several media ------------------------------------------


def mb_release(client: Client, mbid: str) -> dict:
    """The release with its media and tracks, straight from MusicBrainz."""
    rel = musicbrainz(client, f"release/{mbid}", inc="recordings+artist-credits+labels+release-groups")
    if not rel:
        raise NetError("musicbrainz.org: no such release")
    return rel


def credit(ac) -> str:
    return "".join(a.get("name", "") + a.get("joinphrase", "") for a in ac or [])


def box_import(ctx: Ctx, pl: Place, folder: str, mbid: str, discs: list[Folder], back=(),
               rel: dict | None = None) -> tuple[str, int, str] | None:  # fmt: skip
    """A rip in disc folders (or one folder of a release of several media):
    each disc onto one medium of the release by its track lengths, the files
    tagged from that medium, and the folder imported as it is. None when one
    folder fits no run of the media (beets matches it then)."""
    from mediafile import MediaFile

    if rel is None:
        try:
            rel = mb_release(ctx.net(), mbid)
        except NetError as e:
            return "failed", 0, f"MusicBrainz release {mbid}: {e}"
    media = rel.get("media") or []
    cache: dict[str, float] = {}

    def lengths_of(f: str) -> float:
        if f not in cache:
            cache[f] = MediaFile(f).length or 0
        return cache[f]

    if discs:
        mapped = map_discs(discs, media, lengths_of)
        if isinstance(mapped, str):
            return "not-taken", 0, f"disc folders against the {len(media)} media of the release: {mapped}"
    else:
        seq = map_sequence(audio_files(folder), media, lengths_of)
        if isinstance(seq, str):
            return None
        mapped = {f"files {i + 1}": (pos, files) for i, (pos, files) in enumerate(seq)}
    li = (rel.get("label-info") or [{}])[0]
    rg = rel.get("release-group") or {}
    year, month, day = _ymd(rel.get("date"))
    # the album's own year (the folder is named by it) and types, as beets' match writes them
    first_year, first_month, first_day = _ymd(rg.get("first-release-date"))
    types = [x.lower() for x in (rg.get("primary-type"), *(rg.get("secondary-types") or [])) if x]
    alb_artist = credit(rel.get("artist-credit"))
    alb_artist_id = ((rel.get("artist-credit") or [{}])[0].get("artist") or {}).get("id")
    plan = []
    for _, (pos, files) in sorted(mapped.items(), key=lambda x: x[1][0]):
        medium = next(m for m in media if m["position"] == pos)
        for f, t in zip(files, medium["tracks"], strict=True):
            rec = t.get("recording") or {}
            plan.append((f, {
                "title": t.get("title") or rec.get("title"),
                "artist": credit(t.get("artist-credit") or rec.get("artist-credit")) or alb_artist,
                "albumartist": alb_artist, "album": rel.get("title"),
                "track": int(t.get("position") or 0), "tracktotal": len(medium["tracks"]),
                "disc": pos, "disctotal": len(media), "disctitle": medium.get("title") or None,
                "year": year, "month": month, "day": day,
                "original_year": first_year, "original_month": first_month, "original_day": first_day,
                **({"albumtype": types[0], "albumtypes": types} if types else {}),
                "mb_albumid": mbid, "mb_releasetrackid": t.get("id"), "mb_trackid": rec.get("id"),
                "mb_releasegroupid": rg.get("id"), "mb_albumartistid": alb_artist_id,
                "label": (li.get("label") or {}).get("name") or None,
                "catalognum": li.get("catalog-number") or None, "barcode": rel.get("barcode") or None,
                "country": rel.get("country") or None, "media": medium.get("format") or None,
                "albumstatus": rel.get("status"),
            }))  # fmt: skip
    refused = write_all(pl, ctx.task_id, plan)
    if refused:
        return refused[0], 0, refused[1]
    used = {pos for pos, _ in mapped.values()}
    missing = [(m["position"], i) for m in media if m["position"] not in used
               for i in range(1, len(m.get("tracks") or []) + 1)]  # fmt: skip
    order = sorted(mapped.items(), key=lambda x: x[1][0])
    where = ", ".join(f"{os.path.basename(k)} -> {pos}" for k, (pos, _) in order)
    status, n, detail = run_import(ctx, pl, folder, mbid, back, as_is=True, expected=mapped, missing=missing,
                                   scramble="full", cover=True)  # fmt: skip
    return status, n, f"{len(mapped)} discs onto media {where}; {detail}"


def _quality_of(files: list[str]):
    from mediafile import MediaFile

    from .beetsplug.pressings import quality

    items = []
    for f in files:
        try:
            items.append(MediaFile(f))
        except Exception:  # noqa: BLE001 -- a file that does not read is left out
            continue
    return quality(items) if items else None


def in_library(beets, mbid: str, files: list[str]) -> list[dict]:
    """The albums beets has as this release: {id, dir, there, upgrade}. An
    upgrade: this folder is clearly better and has as many tracks. Read from
    beets' database: `beet ls` prints a rate as "44kHz", which is neither a
    number nor the whole rate."""
    from .beetsplug.pressings import better, quality

    if not os.path.isfile(beets.library_db):
        return []
    albums: dict[int, list] = {}
    conn = library.connect_ro(beets.library_db)
    try:
        for r in conn.execute("SELECT a.id, i.format, i.bitdepth, i.samplerate, i.bitrate, i.path FROM albums a"
                              " JOIN items i ON i.album_id = a.id WHERE a.mb_albumid = ? ORDER BY a.id, i.path",
                              (mbid,)):  # fmt: skip
            albums.setdefault(r["id"], []).append(r)
    finally:
        conn.close()
    mine = _quality_of(files)
    out = []
    for aid, rows in albums.items():
        theirs = quality([SimpleNamespace(**{k: r[k] for k in ("format", "bitdepth", "samplerate", "bitrate")})
                          for r in rows])  # fmt: skip
        paths = [library.path_of(r["path"], beets.library_dir) for r in rows]
        out.append({"id": aid, "dir": os.path.dirname(paths[0]), "there": any(os.path.exists(p) for p in paths),
                    "upgrade": bool(mine) and better(mine, theirs) and len(files) >= len(rows)})  # fmt: skip
    return out


def release_import(ctx: Ctx, pl: Place, folder: str, mbid: str, back=()) -> tuple[str, int, str]:
    have = in_library(ctx.beets, mbid, audio_files(folder))
    gone = [a for a in have if not a["there"]]
    if gone:
        cmd = beet_remove(ctx.beets, gone[0]["dir"])
        return "failed", 0, (f"beets still lists album {gone[0]['id']} of this release, whose files are not there:"
                             f" a person runs `{cmd}`, then it is imported again")  # fmt: skip
    if have and not all(a["upgrade"] for a in have) and not ctx.keep_double:
        return "double", 0, "already in the library: " + "; ".join(f"album {a['id']} {a['dir']}" for a in have)
    discs = disc_folders(tree(folder))
    if discs:
        return box_import(ctx, pl, folder, mbid, discs, back)
    try:
        rel = mb_release(ctx.net(), mbid)
    except NetError:
        rel = None  # MusicBrainz unreachable: beets matches it, as before
    if rel and len(rel.get("media") or []) > 1:
        res = box_import(ctx, pl, folder, mbid, [], back, rel)
        if res is not None:
            return res
    return run_import(ctx, pl, folder, mbid, back, search_id=mbid, scramble="repeats")


# --- Discogs, Bandcamp, a person's details ------------------------------------------------------


def discogs_names(artists) -> str:
    """Discogs credits as one string: the ANV if set, " (2)" numbers dropped,
    joined with their join phrases."""
    out = ""
    for a in artists or []:
        name = re.sub(r"\s+\(\d+\)$", "", a.get("anv") or a.get("name") or "")
        join = (a.get("join") or "").strip()
        out += name + (f" {join} " if join not in ("", ",") else (", " if join == "," else ""))
    return out.strip().rstrip(",").strip()


def seconds(d) -> float | None:
    """A duration ("4:05", "1:02:03") in seconds; None for what is not one."""
    try:
        parts = [int(x) for x in str(d).split(":")]
    except ValueError:
        return None
    return sum(v * 60**i for i, v in enumerate(reversed(parts))) if parts and d else None


def discogs_info(d: dict, rid: str) -> dict:
    labels = d.get("labels") or [{}]
    fmt = (d.get("formats") or [{}])[0].get("name", "")
    return {
        "artist": discogs_names(d.get("artists")), "album": d.get("title"),
        "date": str(d.get("released") or d.get("year") or ""),
        # the album's own year; a release with no master is the only one
        "original_date": str(d.get("master_year") or d.get("released") or d.get("year") or ""),
        "label": labels[0].get("name"), "catno": labels[0].get("catno"),
        "country": COUNTRIES.get(d.get("country", ""), d.get("country", "")),
        "media": DISCOGS_MEDIA.get(fmt, fmt),
        "comment": f"Tagged from Discogs: {d.get('uri') or f'https://www.discogs.com/release/{rid}'}",
        "tracks": [{"title": t.get("title"), "artist": discogs_names(t.get("artists")) or None,
                    "seconds": seconds(t.get("duration"))}
                   for t in d.get("tracklist", []) if t.get("type_", "track") == "track"],
    }  # fmt: skip


def discogs_import(ctx: Ctx, pl: Place, folder: str, rid: str, back=()) -> tuple[str, int, str]:
    token = getattr(ctx.settings, "discogs_token", "") or ""
    if not token:
        return "failed", 0, f"Discogs release {rid}: a Discogs pick needs a token (YAMLO_DISCOGS_TOKEN), none is set"
    try:
        d = discogs_release(ctx.net(), rid, token)
    except NetError as e:
        return "failed", 0, f"Discogs release {rid}: {e}"
    if not d:
        return "failed", 0, f"Discogs has no release {rid}"
    status, n, detail = asis_import(ctx, pl, folder, discogs_info(d, rid), f"discogs:{rid}", back,
                                    sets={"discogs_release": rid})  # fmt: skip
    return status, n, f"tagged from Discogs {rid}; {detail}"


def fetch_text(ctx: Ctx, url: str) -> str:
    return ctx.net().get_text(url)


def _balanced(s: str, start: int) -> str:
    """The {...} at s[start], strings and escapes respected."""
    depth, quote, esc = 0, "", False
    for i in range(start, len(s)):
        c = s[i]
        if quote:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == quote:
                quote = ""
        elif c in "\"'":
            quote = c
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return s[start : i + 1]
    return ""


def _tralbum_js(page: str) -> dict:
    """An older page's `var TralbumData = {...};` (a JavaScript object):
    comments dropped, keys quoted, "a" + "b" joined."""
    m = re.search(r"TralbumData\s*=\s*{", page)
    if not m:
        return {}
    js = _balanced(page, m.end() - 1)
    js = re.sub(r"^\s*//.*$", "", js, flags=re.M)
    js = re.sub(r'"\s*\+\s*"', "", js)
    js = re.sub(r"([{,]\s*)([A-Za-z_$][\w$]*)\s*:", r'\1"\2":', js)
    js = re.sub(r",\s*([}\]])", r"\1", js)
    try:
        return json.loads(js)
    except ValueError:
        return {}


def _bc_date(v) -> str:
    if not v:
        return ""
    for fmt in ("%d %b %Y %H:%M:%S %Z", "%d %b %Y %H:%M:%S %z", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            return datetime.strptime(str(v), fmt).date().isoformat()
        except ValueError:
            continue
    y = re.search(r"\b(19|20)\d\d\b", str(v))
    return y.group(0) if y else ""


def bandcamp_info(page: str, url: str) -> dict:
    """The album on a Bandcamp page, from the album data it embeds (the
    `data-tralbum` attribute, or an older page's `TralbumData`): artist,
    title, release date, the tracks with their lengths."""
    m = re.search(r"""data-tralbum=(["'])(.*?)\1""", page, re.S)
    d = {}
    if m:
        try:
            d = json.loads(html.unescape(m.group(2)))
        except ValueError:
            d = {}
    if not d.get("trackinfo"):
        d = _tralbum_js(page)
    if not d.get("trackinfo"):
        raise ValueError("no album data in the page")
    cur = d.get("current") or {}
    tracks = sorted(d["trackinfo"], key=lambda t: t.get("track_num") or 0)
    return {
        "artist": d.get("artist") or cur.get("artist"),
        "album": cur.get("title") or d.get("album_title"),
        "date": _bc_date(cur.get("release_date") or d.get("album_release_date") or cur.get("publish_date")),
        "media": "Digital Media",
        "comment": f"Tagged from Bandcamp: {url}",
        "tracks": [{"title": t.get("title"), "artist": t.get("artist") or None,
                    "seconds": float(t["duration"]) if t.get("duration") else None} for t in tracks],
    }  # fmt: skip


def bandcamp_import(ctx: Ctx, pl: Place, folder: str, url: str, back=()) -> tuple[str, int, str]:
    try:
        info = bandcamp_info(fetch_text(ctx, url), url)
    except NetError as e:
        return "failed", 0, f"Bandcamp page: {e}"
    except ValueError as e:
        return "failed", 0, f"Bandcamp page: {e}"
    status, n, detail = asis_import(ctx, pl, folder, info, f"bandcamp:{url}", back)
    return status, n, f"tagged from Bandcamp; {detail}"


def manual_info(value: str, settings) -> tuple[dict, str]:
    """A manual pick's details: JSON in the pick itself, or a file's path
    (absolute, or under the work dir). (info, name for the record)."""
    if value.lstrip().startswith("{"):
        return json.loads(value), "inline"
    path = value if os.path.isabs(value) else os.path.join(work_dir(settings), value)
    with open(path, encoding="utf-8") as fh:
        return json.load(fh), os.path.basename(path)


def manual_import(ctx: Ctx, pl: Place, folder: str, value: str, back=()) -> tuple[str, int, str]:
    try:
        info, name = manual_info(value, ctx.settings)
    except (OSError, ValueError) as e:
        return "failed", 0, f"the details: {type(e).__name__}"
    status, n, detail = asis_import(ctx, pl, folder, info, f"manual:{name}", back)
    return status, n, f"tagged from the details ({name}); {detail}"


IMPORTERS = {"release": release_import, "discogs": discogs_import, "bandcamp": bandcamp_import,
             "manual": manual_import}  # fmt: skip


def _finish_begun(ctx: Ctx, pl: Place) -> list[dict]:
    """What a killed task had begun with whole discs of this artist, done."""
    from .wholes import file as filing

    if not os.path.isdir(os.path.join(pl.out, "wholes")):
        return []
    return filing.finish(ctx.conn, ctx.settings, pl, ctx.net())


def _filed_before(ctx: Ctx, pl: Place, folder: str, begun: list[dict]) -> tuple[str, int, str] | None:
    """The card's result when its discs went in, but the task was killed
    before it could say so."""
    from .wholes import file as filing
    from .wholes import store

    a = _whole_from(ctx.conn, source_root(pl, folder)[0])
    if a is None or a["state"] != store.THERE:
        return None
    n, wrong = len(store.files(a)), filing.verify(a)
    if wrong:
        return "problems", n, "; ".join(wrong)[:600]
    return "imported", n, f"{len(a['discs'])} discs in the library, uncut, after a task was cut short"


def import_group(ctx: Ctx, cards: list) -> tuple[str, int, str]:
    """One group of cards (one card, or sibling disc folders picked as one
    release): (status, files, detail), the same for each card."""
    kind, value = cards[0]["kind"], cards[0]["value"]
    pl = place(ctx.settings, cards[0])
    begun = _finish_begun(ctx, pl)
    here = [c["folder"] for c in cards if os.path.isdir(c["folder"]) and audio_files(c["folder"])]
    if not here:
        return _filed_before(ctx, pl, cards[0]["folder"], begun) or ("gone", 0, "no audio there any more")
    back: list[tuple[str, str]] = []
    target = here[0]
    if len(here) > 1:
        target, back = gather(here, pl)
    moves_before = len(read_tsv(pl.moves))

    def moved() -> bool:
        rows = [tuple(r[2:4]) for r in read_tsv(pl.moves)[moves_before:] if len(r) >= 4]
        returned = {(dst, src) for src, dst in rows}  # moved, then taken back
        return any(under(src, target) and (src, dst) not in returned for src, dst in rows)

    try:
        left = stale(ctx.beets, prior_albums(pl, [target, *here]))
        if left:
            a, k = left[0]
            status, n, detail = "failed", 0, (
                f"beets still lists {k} tracks of an import taken back ({a}): a person runs "
                f"`{beet_remove(ctx.beets, a)}`, then it is imported again")  # fmt: skip
        else:
            rel = parts.read(target)
            if rel is not None:
                from .wholes.review import whole_import

                status, n, detail = whole_import(ctx, pl, rel, kind, value)
            else:
                # tags are written and the files moved: links get bytes of their own
                for p in audio_files(target):
                    if os.stat(p).st_nlink > 1:
                        links.own_copy(p)
                status, n, detail = IMPORTERS[kind](ctx, pl, target, value, back)
    except Exception:
        if back and not moved():
            put_back(back, pl)
        raise
    if back:
        if not moved():
            put_back(back, pl)
            detail += "; the disc folders are back under their names"
        detail = f"{len(here)} disc folders as one album; {detail}"
    return status, n, detail


# --- the cards -------------------------------------------------------------------------------------


CARD_SQL = """SELECT a.id, a.folder, a.artist_folder, a.status, p.kind, p.value
              FROM albums a LEFT JOIN picks p ON p.album_id = a.id"""


def card(conn, album_id: str):
    row = conn.execute(CARD_SQL + " WHERE a.id = ?", (album_id,)).fetchone()
    if row is None:
        raise KeyError(f"no card {album_id}")
    return row


def select(conn, ids: list[str] | None, keep_double: bool = False) -> tuple[list, dict[str, str]]:
    """(cards to import, {card id: why not} for the ids given that are not).
    keep_double: a card refused as a double is taken too (a person kept it
    on the Doubles page); only cards named by id."""
    if not ids:
        rows = conn.execute(CARD_SQL + " WHERE a.status = 'picked' AND p.kind != 'skip' ORDER BY a.folder").fetchall()
        return rows, {}
    out, skipped = [], {}
    for i in ids:
        row = conn.execute(CARD_SQL + " WHERE a.id = ?", (i,)).fetchone()
        if row is None:
            skipped[i] = "no such card"
        elif not row["kind"] or row["kind"] == "skip":
            skipped[i] = "no release picked"
        elif row["status"] in DONE and not (keep_double and row["status"] == "double"):
            skipped[i] = f"{row['status']} already: undo it first"
        else:
            out.append(row)
    return out, skipped


def groups_of(cards: list) -> list[list]:
    """Cards picked as one release in one parent folder go together."""
    by: dict[tuple, list] = {}
    for c in cards:
        by.setdefault((os.path.dirname(c["folder"]), c["kind"], c["value"]), []).append(c)
    return [by[k] for k in sorted(by)]


def record(conn, album_id: str, task_id: int | None, status: str, value: str, files: int | None,
           detail: str) -> str:  # fmt: skip
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "INSERT INTO results (album_id, task_id, status, value, files, detail, at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (album_id, task_id, status, value, files, detail, db.now()),
        )
        st = review.refresh(conn, album_id)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return st


# --- the task --------------------------------------------------------------------------------------


def _holder(run: tasks.Run) -> str:
    return f"task:{run.id}"


def setup(run: tasks.Run, first: str) -> None:
    s = run.settings
    try:
        run.ctx["lock"] = lock(work_dir(s), KIND, holder=_holder(run))
    except Locked as e:
        raise tasks.Stopped(str(e)) from None
    try:
        beets = make_beets(s, str(s.music_root or ""), run.args.get("plugins"))
    except Stop as e:
        raise tasks.Stopped(str(e)) from None
    run.ctx["picks"] = Ctx(run.conn, s, beets, run.id, dict(run.args.get("sets") or {}),
                           keep_double=bool(run.args.get("keep_double")))  # fmt: skip


def step_import(run: tasks.Run) -> dict:
    ctx: Ctx = run.ctx["picks"]
    conn = run.conn
    done = {r["album_id"] for r in conn.execute("SELECT album_id FROM results WHERE task_id = ?", (run.id,))}
    cards, skipped = select(conn, run.args.get("albums"), keep_double=ctx.keep_double)
    groups = groups_of([c for c in cards if c["id"] not in done])
    counts: Counter = Counter()
    for i, group in enumerate(groups):
        row = conn.execute("SELECT stop_requested FROM tasks WHERE id = ?", (run.id,)).fetchone()
        if row and row["stop_requested"]:
            left = sum(len(g) for g in groups[i:])
            raise tasks.Stopped(f"stop requested; {left} cards left")
        if i and run.stopping():
            raise tasks.Interrupted()  # the next worker goes on with the cards that have no result
        try:
            status, n, detail = import_group(ctx, group)
        except Exception as e:  # noqa: BLE001 -- one card failing is a result, not the end
            log.warning("task %d: card %s failed: %s", run.id, group[0]["id"], type(e).__name__)
            status, n, detail = "failed", 0, type(e).__name__
        for c in group:
            record(conn, c["id"], run.id, status, c["value"], n, detail)
        counts[status] += len(group)
    if any(counts[k] for k in IMPORTED):
        navidrome.request_scan(conn, run.settings, who=_holder(run))
    return {"cards": sum(counts.values()), "counts": dict(sorted(counts.items())), "skipped": skipped}


def teardown(run: tasks.Run, outcome: str, step: str, note: str) -> None:
    if outcome == "interrupted":
        return  # still running: the next worker takes it over, lock and all
    lk = run.ctx.get("lock")
    if lk and lock_holder(os.path.dirname(lk)).split("\t")[1:2] == [_holder(run)]:
        os.unlink(lk)


tasks.kind(KIND, [("import", step_import)], setup=setup, teardown=teardown)


def queue(conn, albums: list[str] | None = None, who: str = "", **opts) -> int:
    """An import-picks task: these cards, or every picked card."""
    args = dict(opts)
    if albums:
        args["albums"] = list(albums)
    return tasks.enqueue(conn, KIND, args, who=who)


# --- undo and reimport --------------------------------------------------------------------------------


def source_root(pl: Place, folder: str) -> tuple[str, list[tuple[str, str]]]:
    """Where the card's files were imported from: its folder, or the album
    folder its disc folder was gathered into, with that gather's pairs."""
    if os.path.isdir(folder):
        return folder, []
    mine = next(((new, old) for new, old in gathers(pl) if old == folder), None)
    if mine is None:
        return folder, []
    album = os.path.dirname(mine[0])
    pairs: dict[str, str] = {}
    for new, old in gathers(pl):  # latest first
        if os.path.dirname(new) == album and new not in pairs and not os.path.exists(old):
            pairs[new] = old
    return album, list(pairs.items())


def undo(conn, settings, album_id: str, who: str = "", apply: bool = True, plugins: list[str] | None = None,
         holder: str | None = None, task_id: int | None = None) -> dict:  # fmt: skip
    """Take an imported pick back into its inbox folder. Raises UndoRefused
    (nothing moved) when it cannot. Returns what it did (or would do) and
    `beet_remove`, the command a person runs to drop the album from beets'
    database. holder: the caller holds the work dir's lock already."""
    c = card(conn, album_id)
    pl = place(settings, c)
    root, pairs = source_root(pl, c["folder"])
    whole = _whole_from(conn, root)
    if whole is not None:
        return _undo_whole(conn, settings, whole, c, pl, root, pairs, who, apply, holder, task_id)
    latest: dict[str, list[str]] = {}
    for r in read_tsv(pl.moves):
        if len(r) >= 4 and r[1] == "item_moved" and under(r[2], root) and r[2] != root:
            latest[r[2]] = r  # each file's latest move only
    if not latest:
        raise UndoRefused(f"no files moved from {root} in the move log")
    albums = {os.path.dirname(r[3]) for r in latest.values()}
    if len(albums) != 1:
        raise UndoRefused(f"the files went to {len(albums)} folders: {sorted(albums)}")
    album = albums.pop()
    plan = []
    for r in latest.values():
        if not os.path.isfile(r[3]):
            raise UndoRefused(f"{r[3]} is not there any more")
        plan.append((r[3], r[2]))
    tracks = len(plan)
    mine = {s for s, _ in plan}
    unknown, covers = [], []
    for dp, _, fns in os.walk(album):
        for n in fns:
            p = os.path.join(dp, n)
            if p in mine:
                continue
            sub = os.path.relpath(p, album)
            head = sub.split(os.sep)[0]
            if head in ("rip", "artwork") and sub != head:
                dst = os.path.join(root, sub[len(head) + 1 :])
            elif os.sep not in sub and os.path.splitext(n)[0].lower() == "cover":
                covers.append(p)
                continue
            else:
                unknown.append(sub)
                continue
            plan.append((p, dst))
    # The album's cover goes back as cover.<ext> in the folder, so that the
    # next import takes it again (the tagger's cover search looks for a
    # cover-named image in the folder itself). When the folder already has a
    # cover-named image, the rip's own, that one stays the cover, and this
    # one is kept aside under a name the search does not take.
    names = _names_at(root) + [os.path.basename(d) for _, d in plan if os.path.dirname(d) == root]
    taken = any(ext_of(n) in IMAGE_EXTS and any(w in n.lower() for w in COVER_WORDS) for n in names)
    for p in covers:
        ext = os.path.splitext(p)[1]
        if not taken:
            dst = os.path.join(root, f"cover{ext}")
            taken = True
        else:
            dst = os.path.join(root, "Covers", f"cover (from the undone import){ext}")
        plan.append((p, dst))
    if unknown:
        raise UndoRefused(f"files in the album folder this does not know: {unknown[:10]}")
    for src, dst in plan:
        if os.path.exists(dst):
            raise UndoRefused(f"{dst} exists")
        if os.stat(src).st_nlink > 1:
            raise UndoRefused(f"{src} is hard-linked")
    folders = [old for _, old in pairs] or [c["folder"]]
    beets = make_beets(settings, str(settings.music_root or ""), plugins)
    out = {"album": album, "folder": root, "tracks": tracks, "extras": len(plan) - tracks,
           "cards": [], "beet_remove": beet_remove(beets, album)}  # fmt: skip
    ids = out["cards"] = _cards_of(conn, album_id, folders)
    if not apply:
        out["moves"] = plan
        return out
    lk = None
    if holder is None:
        try:
            lk = lock(work_dir(settings), "undo-pick", holder=f"undo:{album_id}")
        except Locked as e:
            raise UndoRefused(str(e)) from None
    try:
        for src, dst in plan:
            makedirs_as(os.path.dirname(dst))
            os.rename(src, dst)
        append_tsv(os.path.join(pl.out, "undone.tsv"), [[now(), album_id, s, d] for s, d in plan])
        for dp, _, _ in sorted(os.walk(album), key=lambda w: -len(w[0])):
            if os.path.isdir(dp) and not os.listdir(dp):
                os.rmdir(dp)
        if pairs:
            put_back(pairs, pl)
        for i in ids:
            row = card(conn, i)
            record(conn, i, None, "undone", row["value"] or "", tracks, f"taken back from {album}")
        tasks.event(conn, "pick undone", who, task_id, album=album, cards=ids, tracks=tracks,
                    beet_remove=out["beet_remove"])  # fmt: skip
    finally:
        if lk:
            os.unlink(lk)
    return out


def _cards_of(conn, album_id: str, folders: list[str]) -> list[str]:
    """The card, and the others whose disc folders were imported with it."""
    ids = [album_id]
    for f in folders:
        row = conn.execute("SELECT id FROM albums WHERE folder = ?", (f,)).fetchone()
        if row and row["id"] not in ids:
            ids.append(row["id"])
    return ids


def _whole_from(conn, root: str) -> dict | None:
    """The album the folder went into as whole discs; one taken back while
    the task was killed before its card said so counts (`state` undone)."""
    from .wholes import store

    a = store.of_source(conn, root)
    if a is None or a["state"] == store.THERE:
        return a
    return a if os.path.isdir(root) and any(audio_files(d) for d, _, _ in os.walk(root)) else None


def _undo_whole(conn, settings, a: dict, c, pl: Place, root: str, pairs, who: str, apply: bool, holder: str | None,
                task_id: int | None) -> dict:  # fmt: skip
    """`undo` of a release that went in as whole discs: beets has no part in it."""
    from .wholes import file as filing
    from .wholes import store

    n = len(store.files(a))
    out = {"album": a["folder"], "folder": root, "tracks": n, "extras": 0, "beet_remove": "", "whole": True,
           "cards": _cards_of(conn, c["id"], [old for _, old in pairs] or [c["folder"]])}  # fmt: skip
    if not apply:
        return {**out, "moves": []}
    lk = None
    if holder is None:
        try:
            lk = lock(work_dir(settings), "undo-pick", holder=f"undo:{c['id']}")
        except Locked as e:
            raise UndoRefused(str(e)) from None
    try:
        try:
            if a["state"] == store.THERE:
                out["extras"] = filing.take_out(conn, settings, store.public(a["id"]), who, task_id)["extras"]
        except filing.Refused as e:
            raise UndoRefused(str(e)) from None
        if pairs:
            put_back(pairs, pl)
        for i in out["cards"]:
            record(conn, i, None, "undone", card(conn, i)["value"] or "", n, f"taken back from {a['folder']}")
    finally:
        if lk:
            os.unlink(lk)
    return out


def reimport(conn, settings, album_id: str, who: str = "", holder: str | None = None, task_id: int | None = None,
             **opts) -> dict:  # fmt: skip
    """Undo (when the card is imported), then the import again with -I, once
    beets no longer lists the album taken back. {"undo": ..., "task": id}, or
    {"undo": ..., "waiting_for": the `beet remove` a person runs first}.
    holder: the caller holds the work dir's lock already."""
    c = card(conn, album_id)
    out: dict = {}
    ids = [album_id]
    if c["status"] in IMPORTED:
        out["undo"] = undo(conn, settings, album_id, who, plugins=opts.get("plugins"), holder=holder, task_id=task_id)
        ids = out["undo"]["cards"]
    pl = place(settings, c)
    beets = make_beets(settings, str(settings.music_root or ""), opts.get("plugins"))
    folders = [card(conn, i)["folder"] for i in ids]
    left = stale(beets, prior_albums(pl, folders))
    if left:
        out["waiting_for"] = beet_remove(beets, left[0][0])
        return out
    out["task"] = queue(conn, ids, who, **opts)
    return out


# --- undo and reimport as tasks ------------------------------------------------------------------
#
# The web side mounts the share read-only, so the files move in the worker:
# task kinds `undo` and `reimport`, arguments {"album": card id} (and
# plugins and sets, as import-picks). Each holds the work dir's lock, as
# import-picks does. A refused undo stops the task with the reason (nothing
# moved). The result, `beet_remove` included, is the step's result and goes
# into an event.

CARD_KINDS = ("undo", "reimport")


def _setup_card(run: tasks.Run, first: str) -> None:
    try:
        run.ctx["lock"] = lock(work_dir(run.settings), run.task["kind"], holder=_holder(run))
    except Locked as e:
        raise tasks.Stopped(str(e)) from None


def step_undo(run: tasks.Run) -> dict:
    aid = str(run.args["album"])
    try:
        out = undo(run.conn, run.settings, aid, run.task["who"], plugins=run.args.get("plugins"),
                   holder=_holder(run), task_id=run.id)  # fmt: skip
    except (UndoRefused, KeyError, ValueError, Stop) as e:
        raise tasks.Stopped(f"undo refused: {e}") from None
    # the album's rows in beets' database go only on a person's click: a
    # planned delete on the Deletes page, instead of a command to type
    from . import deletes

    if not out.get("whole"):
        out["delete"] = deletes.plan_quietly(run.conn, run.settings, "library-remove", out["album"], run.task["who"])
    return {k: v for k, v in out.items() if k != "moves"}


def step_reimport(run: tasks.Run) -> dict:
    aid = str(run.args["album"])
    opts = {k: run.args[k] for k in ("plugins", "sets") if k in run.args}
    try:
        out = reimport(run.conn, run.settings, aid, run.task["who"], holder=_holder(run), task_id=run.id, **opts)
    except (UndoRefused, KeyError, ValueError, Stop) as e:
        raise tasks.Stopped(f"reimport refused: {e}") from None
    if "undo" in out:
        out["undo"] = {k: v for k, v in out["undo"].items() if k != "moves"}
    tasks.event(run.conn, "reimport", run.task["who"], run.id, album=aid, waiting_for=out.get("waiting_for"),
                import_task=out.get("task"))  # fmt: skip
    return out


tasks.kind("undo", [("undo", step_undo)], setup=_setup_card, teardown=teardown)
tasks.kind("reimport", [("reimport", step_reimport)], setup=_setup_card, teardown=teardown)


def queue_card(conn, kind_name: str, album: str, who: str = "", **opts) -> int:
    """An undo or reimport task for one card."""
    if kind_name not in CARD_KINDS:
        raise ValueError(f"not a card task: {kind_name}")
    return tasks.enqueue(conn, kind_name, {"album": album, **opts}, who=who)
