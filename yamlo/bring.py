"""From the downloads into an artist's folder: what is new there, what the
artist's old releases have in it, and what goes once the new ones are in.

  compare   each release of the downloads that belongs to an artist against
            the artist's folder and against the library, track by track: the
            same audio, or the same title and a length within four seconds.
            A track inside a disc image counts by its cue sheet. Copies of
            one album are held against each other by their sound, and one of
            them is ticked (copies.py). Reads only.
  bring     the chosen releases are hard-linked into the artist's folder.
            Nothing is copied and nothing in the downloads changes; the
            import copies what it has to write to (links.py). Old releases
            the person gives up are set aside first, in `replaced/` of the
            artist's work folder, so the import does not take both.
  put back  the way back for one that was set aside.
  replaced  a delete kind: what was set aside, once the import is through. A
            person reads the list and runs it.

An artist that was imported before has records of that import, which a second
run in the same folder would be checked against. New releases of such an
artist go into a folder of their own: "Name (2)".

Title and length say what a track is, not that it is the same master: the
page shows what matched and the person decides, release by release."""

import glob
import json
import os
import re
import shutil
import sqlite3
import unicodedata
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

import mutagen

from . import cleanup, copies, db, deletes, library, links, spares, tasks, various
from . import library_files as lf
from .artists import measure, skipped
from .audio import flac_short, wv_image
from .beetsplug.keepextras import read_torrent
from .decode import codec_of
from .normalise.cue import choose_cue
from .normalise.pcm import can_split
from .normalise.plan import Facts, find_images
from .pipeline import Locked, lock, lock_holder, work_dir
from .play import FRAMES, _starts
from .text import AUDIO_EXTS, LOSSLESS_CODECS, SKIP_DIRS, ext_of, junk_name, read_tags
from .wholes import store as wholes

COMPARE, BRING, DELETE = "compare", "bring", "replaced"
NEAR = 4.0  # seconds two lengths of one track may differ
EVERY = "every_pressing"  # the setting: tick every pressing, not one copy of each album
WORTH = 4  # a release is suggested when one track in so many is new
READERS = 8
SAMPLE = 256 << 10
HOLD = ".yamlo-bring"  # links on their way in: hidden, renamed when complete
# what a client calls a file it has not finished
UNFINISHED = (".!qb", ".part", ".!ut", ".aria2", ".crdownload", ".bc!")
NO_TITLE = re.compile(r"(track|audiotrack|untitled|unknown|трек|дорожка)?\d*")
OVER = ("imported", "parked", "freed")


def configured(settings) -> bool:
    return bool(cleanup.configured(settings) and settings.downloads_dir and os.path.isdir(settings.downloads_dir))


def downloads(settings) -> str:
    return os.path.realpath(str(settings.downloads_dir))


def aside_dir(settings, artist: str) -> str:
    return os.path.join(work_dir(settings), artist, "replaced")


def _plain(text: str) -> str:
    t = unicodedata.normalize("NFKD", text or "").casefold().replace("&", " and ")
    return re.sub(r"\(.*?\)|\[.*?\]", " ", t).strip() or t


def norm(text: str) -> str:
    """What is left of a title or a name to compare: letters and digits."""
    return "".join(c for c in _plain(text) if c.isalnum())


LEAD = {"", "the", "va", "various", "variousartists", "ost"}  # words that may stand before a name
PART = re.compile(r"[–—:,/|+]|[\s_]-|-[\s_]")


def holds(folder: str, artist: str) -> int:
    """Whether a folder's name has the artist's as whole words ("rem" is not
    in "Rematch"): 2 at its start, 1 where a part of it starts (after a dash,
    a year, "VA"), 0 otherwise. Amid other words it is one of them: a song
    title can hold any name."""
    want = norm(artist)
    text = "".join(c for c in _plain(folder) if not unicodedata.combining(c))
    found = [m for m in re.finditer(r"\d+|[^\W\d_]+", text) if norm(m[0])]
    words = [m[0] for m in found]
    if not want or want not in "".join(words):
        return 0
    solid = not re.search(r"\s", text)  # a name without spaces: its dashes part it
    for i in range(len(words)):
        before = "".join(w for w in words[:i] if not w.isdigit())
        gap = text[found[i - 1].end() : found[i].start()] if i else ""
        if before not in LEAD and not (PART.search(gap) or (solid and "-" in gap)):
            continue
        run = ""
        for w in words[i:]:
            run += w
            if run == want:
                return 1 if i and words[:i] != ["the"] else 2
            if not want.startswith(run):
                break
    return 0


def title_key(title: str) -> str:
    k = norm(title)
    return "" if NO_TITLE.fullmatch(k) and not (k.isdigit() and len(k) > 2) else k


def good_name(settings, artist: str) -> bool:
    return bool(artist) and artist == artist.strip() and os.sep not in artist and "\0" not in artist and (
        len(artist.encode()) < 200 and not skipped(artist, settings))  # fmt: skip


# --- reading a release ----------------------------------------------------------------------


def units(root: str, leave: set[str] = frozenset()) -> list[str]:
    """The album folders under a root, as an import would take them."""
    keep, _, linked = lf.album_units([root], exclude=leave)
    return sorted({*keep, *linked})


def _dirs(dns: list[str]) -> list[str]:
    return sorted(d for d in dns if d not in SKIP_DIRS and not d.startswith((".", "@")))


def _audio(path: str) -> dict:
    """One audio file: what the comparison needs of it."""
    st = os.lstat(path)
    image = wv_image(path)
    try:
        f = mutagen.File(path)
    except Exception:  # noqa: BLE001 -- unreadable: it goes by its file name
        f = None
    tags, cue = {}, False
    if f is not None:
        _, tags, _, cue = read_tags(f)
    info = getattr(f, "info", None)
    codec = "wavpack" if image else codec_of(f) or ext_of(path)
    seconds = image.seconds if image else getattr(info, "length", 0) or 0
    stem = os.path.splitext(os.path.basename(path))[0].replace("_", " ")
    stem = re.sub(r"^[\d\W]+", "", stem).split(" - ")[-1]
    return {"path": path, "size": st.st_size, "ino": links.inode(st), "seconds": seconds, "cue": cue,
            "md5": getattr(info, "md5_signature", 0) or 0, "title": tags.get("title") or stem,
            "lossless": codec in LOSSLESS_CODECS, "codec": codec}  # fmt: skip


def read(unit: str, root: str, stopping=lambda: False) -> dict:
    """A release: its files and its tracks, those inside a disc image too."""
    files, tracks, unfinished, unsplit = [], [], False, False
    nbytes = 0
    for dp, dns, fns in os.walk(unit):
        dns[:] = _dirs(dns)
        if stopping():
            raise tasks.Interrupted()
        nbytes += sum(os.lstat(os.path.join(dp, n)).st_size for n in fns)
        unfinished |= any(n.lower().endswith(UNFINISHED) for n in fns)
        names = {n for n in fns if ext_of(n) in AUDIO_EXTS and not n.startswith(".") and not junk_name(n)}
        names = {n for n in names if not os.path.islink(os.path.join(dp, n))}
        if not names:
            continue
        with ThreadPoolExecutor(READERS) as ex:
            here = {os.path.basename(a["path"]): a for a in ex.map(_audio, [os.path.join(dp, n) for n in names])}
        facts = {n: Facts(codec=a["codec"], duration=a["seconds"], cuesheet=a["cue"]) for n, a in here.items()}
        images = find_images(dp, sorted(fns), names, facts)
        unsplit |= not all(can_split(os.path.join(dp, n)) for n in images)
        for n, a in sorted(here.items()):
            files.append(a)
            try:
                starts = _starts(a["path"], choose_cue(images[n])["entry"], a["seconds"]) if n in images else []
            except (KeyError, ValueError):  # a cue without its index points
                starts = []
            ends = [at for _, at in starts[1:]] + [a["seconds"] * FRAMES]
            if starts:
                tracks += [{"title": t.get("title") or f"Track {i:02d}", "seconds": (end - at) / FRAMES, "file": a,
                            "at": at / FRAMES}
                           for i, ((t, at), end) in enumerate(zip(starts, ends, strict=True), 1)]  # fmt: skip
            else:
                tracks.append({"title": a["title"], "seconds": a["seconds"], "file": a, "at": 0.0})
    for t in tracks:
        t["key"] = title_key(t["title"])
    return {"folder": os.path.relpath(unit, root), "files": files, "tracks": tracks, "bytes": nbytes,
            "unfinished": unfinished, "unsplit": unsplit}  # fmt: skip


VARIOUS = {"various artists", "various", "compilations"}


def landed(settings, artist: str) -> tuple[set[str], set[str]]:
    """Where this artist's imports put files in the library: the files, and
    the artist folders, which can have other names (an alias, a side project)."""
    root, files = os.path.abspath(str(settings.library_dir)) + os.sep, set()
    work = glob.escape(os.path.join(work_dir(settings), artist))
    for log in glob.glob(os.path.join(work, "beets", "moves.tsv")) + glob.glob(
            os.path.join(work + " ([0-9]*)", "beets", "moves.tsv")):  # fmt: skip
        files |= {d for d in lf.read_moves(log).values() if d.startswith(root)}
    tops = {d[len(root):].split(os.sep)[0] for d in files if d.count(os.sep) > root.count(os.sep)}  # fmt: skip
    return files, {t for t in tops if t.lower() not in VARIOUS}


def in_library(settings, artist: str | None) -> list[dict]:
    """The library's tracks by the artist, and what the artist's imports
    brought under other names: title, seconds, lossless, path. None: all."""
    return in_beets(settings, artist) + in_discs(settings, artist)


def in_discs(settings, artist: str | None) -> list[dict]:
    """`in_library` of the albums kept as whole discs."""
    want, out = norm(artist or ""), []
    if not settings.app_db or not os.path.isfile(settings.app_db):
        return out
    conn = db.connect(settings.app_db)
    try:
        for a in wholes.all_there(conn):
            mine = artist is None or a["artist_folder"] == artist or norm(a["albumartist"]) == want
            out += [{"key": title_key(t["title"] or ""), "seconds": t["length"] or 0, "path": t["path"],
                     "disc": t["disc"], "lossless": ext_of(t["path"]) != "mp3"}
                    for t in wholes.items(a) if mine or norm(t["artist"] or "") == want]  # fmt: skip
    finally:
        conn.close()
    return out


def in_beets(settings, artist: str | None) -> list[dict]:
    path = settings.beets_library
    if not path or not os.path.isfile(path):
        return []
    conn = sqlite3.connect(f"file:{os.path.abspath(path)}?mode=ro", uri=True, timeout=10)
    try:
        conn.create_function("norm", 1, lambda v: norm(library.text(v) or ""), deterministic=True)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(items)")}
        who = [c for c in ("albumartist", "artist") if c in cols]
        if not who or not {"title", "length", "path"} <= cols:
            return []
        root = os.path.abspath(str(settings.library_dir)) if settings.library_dir else ""
        fields = "title, length, path, " + ", ".join(c if c in cols else "''" for c in ("format", "disc"))
        if artist is None:
            order = [c for c in ("album_id", "disc", "track") if c in cols] or ["path"]
            return _tracks(root, conn.execute(f"SELECT {fields} FROM items ORDER BY {', '.join(order)}"))
        names = conn.execute(" UNION ".join(f"SELECT DISTINCT {c} FROM items WHERE norm({c}) = ?" for c in who),
                             [norm(artist)] * len(who)).fetchall()  # fmt: skip
        names = [r[0] for r in names]
        files, tops = landed(settings, artist) if root else (set(), set())

        def ours(p) -> bool:
            full = os.path.join(root, os.fsdecode(p or b""))
            return full in files or full[len(root) + 1 :].split(os.sep)[0] in tops

        conn.create_function("ours", 1, ours, deterministic=True)
        marks = ", ".join("?" * len(names))
        rows = conn.execute(f"SELECT {fields} FROM items WHERE " + " OR ".join(f"{c} IN ({marks})" for c in who)
                            + (" OR ours(path)" if files else ""),
                            names * len(who)).fetchall()  # fmt: skip
        return _tracks(root, rows)
    finally:
        conn.close()


def _tracks(root: str, rows) -> list[dict]:
    return [{"key": title_key(library.text(t) or ""), "seconds": n or 0,
             "path": os.path.join(root, os.fsdecode(p or b"")), "disc": disc or 1,
             "lossless": ext_of(library.text(p) or "") in ("flac", "wv", "ape", "wav", "aiff") or f == "ALAC"}
            for t, n, p, f, disc in rows]  # fmt: skip


# --- the comparison -----------------------------------------------------------------------------


def _sample(path: str, size: int) -> bytes:
    """The start, the middle and the end of a file."""
    with open(path, "rb") as fh:
        out = fh.read(SAMPLE)
        for at in (size // 2, max(0, size - SAMPLE)):
            fh.seek(at)
            out += fh.read(SAMPLE)
    return out


class Finder:
    """Which of a set of releases have a track: by the audio itself (one
    file under two names, a FLAC's MD5, or the size and three samples), else by
    title and length."""

    def __init__(self, releases: list[dict]):
        self.keys, self.md5, self.size, self.samples = defaultdict(list), defaultdict(set), defaultdict(list), {}
        for i, r in enumerate(releases):
            for t in r["tracks"]:
                if t["key"]:
                    self.keys[t["key"]].append((t["seconds"], i, t["file"]["lossless"]))
            for a in r["files"]:
                if a["md5"]:
                    self.md5[a["md5"]].add((i, a["lossless"]))
                if a["size"]:
                    self.size[a["size"]].append((a, i))

    def _read(self, a: dict) -> bytes:
        if a["path"] not in self.samples:
            self.samples[a["path"]] = _sample(a["path"], a["size"])
        return self.samples[a["path"]]

    def file(self, a: dict) -> set[tuple[int, bool]]:
        out = set(self.md5.get(a["md5"], ())) if a["md5"] else set()
        for b, i in self.size.get(a["size"], ()):
            if (i, b["lossless"]) not in out and (a["ino"] == b["ino"] or self._read(a) == self._read(b)):
                out.add((i, b["lossless"]))
        return out

    def track(self, t: dict) -> set[tuple[int, bool]]:
        return {(i, ll) for s, i, ll in self.keys.get(t["key"], ()) if abs(s - t["seconds"]) <= NEAR}

    def other_length(self, t: dict) -> bool:
        return bool(t["key"]) and t["key"] in self.keys


def shelved(settings, artist: str) -> tuple[Finder, int]:
    """The library to look in, each album folder as a release, by its files'
    audio too: an import gives tracks other titles, and many have none."""
    folders, n = _shelf(settings, in_library(settings, artist))
    return Finder(list(folders.values())), n


def shelved_any(settings, new: list[dict], stopping=lambda: False) -> tuple[Finder, int, dict]:
    """`shelved` for a collection: the albums of the whole library that are
    those of the releases, and the tracks found there (various.there)."""
    tracks = in_library(settings, None)
    albums, found = various.there(new, tracks, _album_dir, stopping)
    mine = set(albums)
    folders, n = _shelf(settings, [t for t in tracks if _album_dir(t["path"]) in mine])
    return Finder([folders[a] for a in albums]), n, found


def _shelf(settings, tracks: list[dict]) -> tuple[dict, int]:
    def audio(p: str) -> list[dict]:
        try:
            return [_audio(p)]
        except OSError:
            return []  # not there any more

    with ThreadPoolExecutor(settings.workers) as ex:
        files = [a for got in ex.map(audio, sorted({t["path"] for t in tracks})) for a in got]
    folders = defaultdict(lambda: {"files": [], "tracks": []})
    for a in files:
        folders[_album_dir(a["path"])]["files"].append(a)
    for t in tracks:
        folders[_album_dir(t["path"])]["tracks"].append({**t, "file": t})
    return folders, len(tracks)


def _album_dir(path: str) -> str:
    d = os.path.dirname(path)
    return os.path.dirname(d) if lf.DISC_DIR.match(os.path.basename(d)) else d


def every(new: list[dict], out: list[dict], in_new: Finder, lib: Finder) -> set[int]:
    """The releases to take, by number, for one who wants every pressing: all
    but a lossy one that is not the only copy, and one whose very audio comes
    in with another or is in the library."""
    took = []

    def all_in(finder: Finder, r: dict) -> set[int]:
        found = [{i for i, _ in finder.file(a)} for a in r["files"]]
        return set.intersection(*found) if found else set()

    for i in sorted(range(len(new)), key=lambda i: (not out[i]["here"], not out[i]["pick"], i)):
        r = new[i]
        if r["unfinished"] or r["unsplit"] or not r["files"]:
            continue
        if not out[i]["pick"] and not out[i]["here"]:
            if not all(a["lossless"] for a in r["files"]) or all_in(lib, r):
                continue
            if any(j in took and len(new[j]["files"]) == len(r["files"]) for j in all_in(in_new, r)):
                continue
        took.append(i)
    return {i for i in took if not out[i]["here"]}


def tops(settings, artist: str, also: list[str]) -> list[str]:
    """The folders at the top of the downloads that belong to the artist:
    named after them, sharing a file (name and size) with their folder, or
    added by hand."""
    down = downloads(settings)
    mine = set()
    top = cleanup.artist_dir(settings, artist)
    if os.path.isdir(top):
        mine = {(os.path.basename(p), st.st_size) for p, st in cleanup.files_of(top).items() if cleanup._is_audio(p)}
    out = []
    for name in top_folders(settings):
        path = os.path.join(down, name)
        found = name in also or holds(name, artist) > 0
        if not found and mine:
            found = any((os.path.basename(p), st.st_size) in mine for p, st in cleanup.files_of(path).items())
        if found:
            out.append(name)
    return out


def top_folders(settings) -> list[str]:
    try:
        with os.scandir(downloads(settings)) as it:
            return _dirs([e.name for e in it if e.is_dir(follow_symlinks=False)])
    except OSError:
        return []


def stamp(top: str) -> dict | None:
    """What tells that files came or went in a folder, without a look at any
    of them: the newest change of its directories, and how many there are.
    A hard link made elsewhere changes neither. None: it cannot be read."""
    newest, dirs, todo = 0, 0, [top]
    try:
        while todo:
            path = todo.pop()
            newest, dirs = max(newest, os.stat(path).st_mtime_ns), dirs + 1
            with os.scandir(path) as it:
                todo += [os.path.join(path, d) for d in _dirs([e.name for e in it if e.is_dir(follow_symlinks=False)])]
    except OSError:
        return None
    return {"mtime": newest, "dirs": dirs}


def still_broken(settings, artist: str) -> set[str]:
    """What stopped the last decode, without what the rules take by now."""
    paths = [p for p, _, _ in cleanup.stops(settings, artist)]
    with ThreadPoolExecutor(settings.workers) as ex:
        good = ex.map(lambda p: bool(wv_image(p)) or (ext_of(p) == "flac" and flac_short(p) > 0), paths)
        return {p for p, ok in zip(paths, good, strict=True) if not ok}


def compare(settings, artist: str, also: list[str], stopping=lambda: False, cache=None, collection=False) -> dict:
    down, top = downloads(settings), cleanup.artist_dir(settings, artist)
    names = tops(settings, artist, also)
    stamps = {n: stamp(os.path.join(down, n)) for n in names}  # first: what changes from here on was not seen
    leave = {os.path.join(down, n) for n in top_folders(settings)} - {os.path.join(down, n) for n in names}
    new = [read(u, down, stopping) for u in units(down, leave)] if names else []
    # what is there already as a link is the download itself, not an old release
    theirs = {a["ino"] for r in new for a in r["files"]}
    everything = [read(u, top, stopping) for u in units(top)] if os.path.isdir(top) else []
    old = [r for r in everything if any(a["ino"] not in theirs for a in r["files"])]
    there = {a["ino"] for r in everything for a in r["files"]}
    stops = still_broken(settings, artist) if old else set()
    good = [{**r, "files": [a for a in r["files"] if a["path"] not in stops],
             "tracks": [t for t in r["tracks"] if t["file"]["path"] not in stops]} for r in old]  # fmt: skip
    if collection:
        lib, shelf, found = shelved_any(settings, new, stopping)
    else:
        (lib, shelf), found = shelved(settings, artist), {}

    def held(t: dict) -> set[tuple[int, bool]]:
        return lib.track(t) | lib.file(t["file"]) | found.get(id(t), set())

    in_old, in_new = Finder(good), Finder(new)
    # copies of one album whose titles are written otherwise
    spelt_old, spelt_new = copies.also_there(new, good), copies.also_there(old, new)
    # a broken file here is no reason to leave the good one out, but the very
    # same bytes from the downloads would mend nothing
    broken = defaultdict(list)
    for r in old:
        for a in r["files"]:
            if a["path"] in stops:
                broken[a["size"]].append(a["path"])
    hurt = {t["key"] for r in old for t in r["tracks"] if t["file"]["path"] in stops} - {""}
    out_new, out_old, lacking = [], [], []
    for n, r in enumerate(new):
        same = {a["path"]: in_old.file(a)
                or any(cleanup.same_bytes(a["path"], b, stopping) for b in broken.get(a["size"], ()))
                for a in r["files"]}  # fmt: skip
        fresh, n_old, n_lib, other, mends = [], 0, 0, 0, 0
        lacking.append([])
        for i, t in enumerate(r["tracks"]):
            if stopping():
                raise tasks.Interrupted()
            o = bool(same[t["file"]["path"]] or in_old.track(t) or spelt_old.get((n, i)))
            li = bool(held(t))
            n_old, n_lib = n_old + o, n_lib + li
            if not o and not li:
                fresh.append(t["title"])
                mends += t["key"] in hurt
                lacking[-1].append((t["key"] or f"{r['folder']}/{t['title']}", t["seconds"], t["key"] in hurt))
                other += in_old.other_length(t) or lib.other_length(t)
        out_new.append({
            **_shape(r), "same": sum(bool(v) for v in same.values()), "old": n_old, "library": n_lib,
            "fresh": fresh, "other_length": other, "mends": mends,
            "adds": False, "here": bool(r["files"]) and all(a["ino"] in there for a in r["files"]),
        })  # fmt: skip
    # a disc that neither plays whole nor can be cut would wait in Review: it adds nothing
    lacking = [[] if r["unsplit"] else x for r, x in zip(new, lacking, strict=True)]
    for i in suggest(lacking, [r["tracks"] for r in out_new], {i for i, r in enumerate(out_new) if r["here"]}):
        out_new[i]["adds"] = not out_new[i]["here"] and not out_new[i]["unfinished"]
    said, take = copies.compare(new, lambda t: {i for i, _ in held(t)}, {i for i, r in enumerate(out_new) if r["here"]},
                                cache or copies.Cache(), settings.workers, stopping)  # fmt: skip
    for i, r in enumerate(out_new):
        r |= {"copies": said[i], "pick": i in take and not r["here"] and not r["unfinished"]}
    wanted = every(new, out_new, in_new, lib)
    for i, r in enumerate(out_new):
        r["every"] = i in wanted
    for n, r in enumerate(old):
        same = {a["path"]: in_new.file(a) for a in r["files"]}
        twin = {a["path"]: in_old.file(a) for a in r["files"]}
        rows = []
        for k, t in enumerate(r["tracks"]):
            hits = same[t["file"]["path"]] | in_new.track(t) | spelt_new.get((n, k), set())
            stored = held(t)
            beside = {(i, ll) for i, ll in twin[t["file"]["path"]] | in_old.track(t) if i != n}
            better = any(ll for _, ll in hits | stored | beside) or not t["file"]["lossless"]
            rows.append([t["title"], sorted({i for i, _ in hits}), bool(stored), better,
                         sorted({i for i, _ in beside})])  # fmt: skip
        out_old.append({**_shape(r), "same": sum(bool(v) for v in same.values()), "rows": rows,
                        "broken": sum(a["path"] in stops for a in r["files"]),
                        "whole": r["folder"] == "."})  # fmt: skip
    return {"tops": names, "stamps": stamps, "new": out_new, "old": out_old, "shelf": shelf}


def suggest(lacking: list[list[tuple[str, float, bool]]], tracks: list[int], here: set[int] = frozenset()) -> list[int]:
    """The releases worth bringing in, by number: from the one with most new
    tracks on, each that still adds a quarter of its own, or a good copy of a
    track that is broken here (the third value). A discography holds
    an album in many pressings, and one of them is enough. Those that are
    `here` count first."""
    out, have = [], defaultdict(list)
    for i in sorted(range(len(lacking)), key=lambda i: (i not in here, -len(lacking[i]))):
        adds = [x for x in lacking[i] if not any(abs(x[1] - s) <= NEAR for s in have[x[0]])]
        if adds and (len(adds) * WORTH >= tracks[i] or any(m for _, _, m in adds)):
            out.append(i)
            for k, s, _ in adds:
                have[k].append(s)
    return out


def _shape(r: dict) -> dict:
    codecs = Counter(a["codec"] for a in r["files"])
    return {"folder": r["folder"], "audio": len(r["files"]), "tracks": len(r["tracks"]), "bytes": r["bytes"],
            "codecs": ", ".join(c for c, _ in codecs.most_common()), "unfinished": r["unfinished"],
            "unsplit": r["unsplit"]}  # fmt: skip


def summary(result: dict) -> dict:
    new = result["new"]
    return {"releases": len(new), "with_new": sum(bool(r["fresh"]) for r in new), "picked": sum(r["pick"] for r in new),
            "new_tracks": sum(len(r["fresh"]) for r in new), "here": sum(r["here"] for r in new),
            "every": sum(r["every"] for r in new),
            "old": len(result["old"])}  # fmt: skip


def step_compare(run: tasks.Run) -> dict:
    s, artist = run.settings, run.args["artist"]
    if not configured(s):
        raise tasks.Stopped("no music root, work dir or downloads folder")
    if not good_name(s, artist):
        raise tasks.Stopped(f"not an artist's folder: {artist}")
    row = run.conn.execute("SELECT also FROM brings WHERE artist = ?", (artist,)).fetchone()
    also = json.loads(row["also"]) if row else []
    result = compare(s, artist, also, run.stopping, copies.Cache(run.conn), artist in various.groups(run.conn))
    done = summary(result)
    run.conn.execute(
        """INSERT INTO brings (artist, summary, result, task_id, updated) VALUES (?, ?, ?, ?, ?)
           ON CONFLICT (artist) DO UPDATE SET summary = excluded.summary, result = excluded.result,
           task_id = excluded.task_id, updated = excluded.updated""",
        (artist, json.dumps(done), json.dumps(result, ensure_ascii=False), run.id, db.now()),
    )
    return done


tasks.kind(COMPARE, [("compare", step_compare)])


# --- bringing in ------------------------------------------------------------------------------------


def status_of(conn, artist: str) -> str:
    r = conn.execute("SELECT status FROM artists WHERE name = ?", (artist,)).fetchone()
    return r["status"] if r else ""


def ran_before(conn, settings, artist: str) -> bool:
    """Whether an import of this folder has moved anything: its records are
    what the next check goes by."""
    out = os.path.join(work_dir(settings), artist)
    return status_of(conn, artist) in OVER or any(
        os.path.exists(os.path.join(out, *p)) for p in (("beets", "moves.tsv"), ("parked.tsv",)))  # fmt: skip


def folder_for(conn, settings, artist: str) -> str:
    """The artist folder new releases go into: the artist's own, or, when that
    one was imported before, the first "Name (n)" that was not."""
    name, n = artist, 1
    while ran_before(conn, settings, name):
        n += 1
        name = f"{artist} ({n})"
    return name


def busy(conn, artist: str) -> bool:
    return bool(conn.execute(
        "SELECT 1 FROM tasks WHERE kind = 'artist' AND state IN ('queued', 'running')"
        " AND json_extract(args, '$.artist') = ? AND COALESCE(json_extract(args, '$.plan'), 0) = 0",
        (artist,)).fetchone())  # fmt: skip


def inside(root: str, rel: str) -> str:
    """The real path of a folder below a root; anything else is refused."""
    path = os.path.join(root, rel)
    if not rel or os.path.normpath(rel) != rel or os.path.isabs(rel) or rel.split(os.sep)[0] in ("..", "."):
        raise ValueError(f"not a folder of the list: {rel}")
    if os.path.realpath(path) != path or not os.path.isdir(path):
        raise ValueError(f"no such folder: {rel}")
    return path


def choose(conn, settings, artist: str, bring: list[str], drop: list[str]) -> dict:
    """The task's arguments for what the person chose, checked against the
    last comparison; ValueError says what is wrong."""
    row = conn.execute("SELECT result FROM brings WHERE artist = ?", (artist,)).fetchone()
    if row is None:
        raise ValueError(f"{artist} has not been compared")
    if not bring and not drop:
        raise ValueError("nothing chosen")
    result = json.loads(row["result"])
    new, old = {r["folder"]: r for r in result["new"]}, {r["folder"]: r for r in result["old"]}
    for f in bring:
        if f not in new:
            raise ValueError(f"not in the comparison: {f}")
        if new[f]["here"]:
            raise ValueError(f"already in the artist's folder: {f}")
        if new[f]["unfinished"]:
            raise ValueError(f"not downloaded to the end: {f}")
    for f in drop:
        if f not in old or old[f]["whole"]:
            raise ValueError(f"not an old release: {f}")
    if drop and ran_before(conn, settings, artist):
        raise ValueError(f"{artist} was imported already: its old folder is that import's record")
    target = folder_for(conn, settings, artist)
    if busy(conn, target) or status_of(conn, target).startswith("running"):
        raise ValueError(f"{target} is being imported")
    order = [r["folder"] for r in result["new"]]
    have = {order.index(f) for f in bring} | {i for i, r in enumerate(result["new"]) if r["here"]}
    stay = {i for i, r in enumerate(result["old"]) if r["folder"] not in drop}
    lost = {f: [t for t, by, shelved, _, beside in old[f]["rows"]
                if not shelved and not have & set(by) and not stay & set(beside)] for f in drop}  # fmt: skip
    return {"artist": artist, "target": target, "bring": sorted(set(bring)), "drop": sorted(set(drop)),
            "lost": {f: v for f, v in lost.items() if v}}  # fmt: skip


def link_tree(src: str, dst: str, skip: set[str] = frozenset()) -> int:
    """`dst` as hard links of every file of `src` but those to skip; how many."""
    n = 0
    for dp, dns, fns in os.walk(src):
        dns[:] = [d for d in _dirs(dns) if not os.path.islink(os.path.join(dp, d))]
        to = os.path.normpath(os.path.join(dst, os.path.relpath(dp, src)))
        os.makedirs(to, exist_ok=True)
        for f in fns:
            p = os.path.join(dp, f)
            if lf.clutter(f) or os.path.islink(p) or p in skip:
                continue
            if f.lower().endswith(UNFINISHED):
                raise tasks.Stopped(f"not downloaded to the end: {p}")
            os.link(p, os.path.join(to, f))
            n += 1
    return n


def free_name(path: str) -> str:
    out, n = path, 1
    while os.path.lexists(out):
        n += 1
        out = f"{path} (downloads{'' if n == 2 else f' {n - 1}'})"
    return out


def drop_empty(path: str, top: str) -> None:
    """The folders a move left empty, up to `top`."""
    while path.startswith(top + os.sep):
        try:
            os.rmdir(path)
        except OSError:
            return
        path = os.path.dirname(path)


def set_aside(settings, artist: str, rel: str) -> bool:
    """An old release out of the artist's folder; False when an earlier turn
    of this task did it. Its .torrent files go into the store first."""
    src_root, dst = cleanup.artist_dir(settings, artist), os.path.join(aside_dir(settings, artist), rel)
    if not os.path.lexists(os.path.join(src_root, rel)) and os.path.isdir(dst):
        return False
    try:
        src = inside(src_root, rel)
    except ValueError as e:
        raise tasks.Stopped(f"{e}; compare again") from None
    if os.path.lexists(dst):
        raise tasks.Stopped(f"set aside already: {rel}")
    if settings.torrents_dir:
        lf.torrents([src], str(settings.torrents_dir))
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    os.rename(src, dst)
    drop_empty(os.path.dirname(src), src_root)
    return True


def _setup(run: tasks.Run, first: str) -> None:
    try:
        run.ctx["lock"] = lock(work_dir(run.settings), run.args["target"], holder=f"task:{run.id}")
    except Locked as e:
        raise tasks.Stopped(str(e)) from None


def _teardown(run: tasks.Run, outcome: str, step: str, note: str) -> None:
    lk = run.ctx.get("lock")
    if lk and outcome != "interrupted" and lock_holder(os.path.dirname(lk)).split("\t")[1:2] == [f"task:{run.id}"]:
        os.unlink(lk)


def _queue(conn, settings, target: str, note: str) -> None:
    """The artist's row: queued, with what its folder holds now."""
    top = cleanup.artist_dir(settings, target)
    n, size = measure(top) if os.path.isdir(top) else (0, 0)
    conn.execute(
        """INSERT INTO artists (name, status, audio_files, size_bytes, note, source, updated)
           VALUES (?, ?, ?, ?, ?, 'downloads', ?)
           ON CONFLICT (name) DO UPDATE SET status = excluded.status, audio_files = excluded.audio_files,
           size_bytes = excluded.size_bytes, note = excluded.note, updated = excluded.updated""",
        (target, "queued" if n else "empty", n, size, note, db.now()),
    )


def step_bring(run: tasks.Run) -> dict:
    s, a = run.settings, run.args
    artist, target = a["artist"], a["target"]
    if not configured(s):
        raise tasks.Stopped("no music root, work dir or downloads folder")
    if ran_before(run.conn, s, target) or busy(run.conn, target):
        raise tasks.Stopped(f"{target} was imported, or is being imported, since this was chosen: compare again")
    down, top = downloads(s), cleanup.artist_dir(s, target)
    if os.path.isdir(down) and os.stat(down).st_dev != os.stat(str(s.music_root)).st_dev:
        raise tasks.Stopped("the downloads folder is on another file system: it cannot be linked from")
    if a["drop"]:
        row = run.conn.execute("SELECT aside FROM brings WHERE artist = ?", (artist,)).fetchone()
        lost = {**json.loads(row["aside"] if row else "{}"), **{f: a["lost"].get(f, []) for f in a["drop"]}}
        run.conn.execute("UPDATE brings SET aside = ? WHERE artist = ?",
                         (json.dumps(lost, ensure_ascii=False), artist))  # fmt: skip
    for rel in a["drop"]:
        set_aside(s, artist, rel)
    hold = os.path.join(top, HOLD)
    if os.path.isdir(hold):  # an earlier turn of this task: links only
        shutil.rmtree(hold)
    there = {links.inode(st) for st in links.linked_audio(top).values()} if os.path.isdir(top) else set()
    files = done = 0
    skip = spares.marked(run.conn)  # copies of tracks there are as FLAC
    for n, rel in enumerate(a["bring"]):
        if run.stopping():
            raise tasks.Interrupted()
        try:
            src = inside(down, rel)
        except ValueError as e:
            raise tasks.Stopped(f"{e}; compare again") from None
        audio = [st for p, st in cleanup.files_of(src).items() if cleanup._is_audio(p) and p not in skip]
        if audio and all(links.inode(st) in there for st in audio):
            continue  # brought in before the worker restarted
        files += link_tree(src, os.path.join(hold, str(n)), skip)
        dst = free_name(os.path.join(top, rel))
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        os.rename(os.path.join(hold, str(n)), dst)
        done += 1
    if os.path.isdir(hold):
        os.rmdir(hold)
    note = f"{len(a['bring'])} releases linked from the downloads" if a["bring"] else ""
    if a["drop"]:
        note += ("; " if note else "") + f"{len(a['drop'])} old ones set aside"
    _queue(run.conn, s, target, note)
    tasks.event(run.conn, "brought in", run.task["who"], run.id, target, releases=a["bring"], aside=a["drop"])
    tasks.enqueue(run.conn, COMPARE, {"artist": artist}, who=run.task["who"])
    return {"releases": done, "files": files, "aside": len(a["drop"]), "folder": target}


tasks.kind(BRING, [("bring", step_bring)], setup=_setup, teardown=_teardown)


# --- what was set aside ----------------------------------------------------------------------------------


def aside(settings, artist: str) -> list[dict]:
    top = aside_dir(settings, artist)
    if not os.path.isdir(top):
        return []
    out = []
    for u in units(top):
        n, size = measure(u)
        out.append({"folder": os.path.relpath(u, top), "audio": n, "bytes": size})
    return out


def step_back(run: tasks.Run) -> dict:
    s, artist, rel = run.settings, run.args["artist"], run.args["folder"]
    top, dst = aside_dir(s, artist), os.path.join(cleanup.artist_dir(s, artist), rel)
    try:
        src = inside(os.path.realpath(top), rel)
    except ValueError as e:
        raise tasks.Stopped(str(e)) from None
    if ran_before(run.conn, s, artist) or busy(run.conn, artist):
        raise tasks.Stopped(f"{artist} was imported, or is being imported: its folder does not change now")
    if os.path.lexists(dst):
        raise tasks.Stopped(f"there is a folder of that name again: {rel}")
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    os.rename(src, dst)
    drop_empty(os.path.dirname(src), os.path.dirname(os.path.realpath(top)))
    _queue(run.conn, s, artist, f"put back: {rel}")
    tasks.enqueue(run.conn, COMPARE, {"artist": artist}, who=run.task["who"])
    return {"folder": rel}


tasks.kind("put-back", [("put back", step_back)], setup=_setup, teardown=_teardown)


def _in_store(settings, path: str) -> bool:
    t = read_torrent(path)
    return bool(t and settings.torrents_dir and os.path.exists(os.path.join(settings.torrents_dir, f"{t[0]}.torrent")))


def plan_replaced(conn, settings, artist: str) -> dict:
    top = aside_dir(settings, artist)
    if not good_name(settings, artist) or not os.path.isdir(top):
        raise tasks.Stopped(f"{artist}: nothing is set aside")
    status = status_of(conn, artist)
    if status not in OVER:
        raise tasks.Stopped(f"{artist} is {status or 'not in the queue'}: import the new releases first")
    files, kept, dirs = [], 0, [top]
    for dp, dns, fns in os.walk(top):
        dirs += [os.path.join(dp, d) for d in dns if not os.path.islink(os.path.join(dp, d))]
        for f in sorted(fns):
            p = os.path.join(dp, f)
            if f.lower().endswith(".torrent") and not _in_store(settings, p):
                kept += 1
                continue
            files.append(cleanup._mark(p, os.lstat(p)))
    row = conn.execute("SELECT aside FROM brings WHERE artist = ?", (artist,)).fetchone()
    lost = json.loads(row["aside"]) if row else {}
    there = aside(settings, artist)
    checks = [f"{artist} is {status}: the new releases went through the import and its check"]
    for r in there:
        gone = lost.get(r["folder"], [])
        if gone:
            more = f" and {len(gone) - 5} more" if len(gone) > 5 else ""
            checks.append(f"{r['folder']}: {len(gone)} tracks found nowhere else: {', '.join(gone[:5])}{more}")
    if kept:
        checks.append(f"{kept} .torrent files stay: the store does not have them")
    gb = sum(f["size"] for f in files) / 1e9
    return {"files": files, "dirs": sorted(dirs), "artist": artist, "checks": checks,
            "summary": f"{artist}: {len(there)} replaced old releases, {len(files)} files, {gb:.2f} GB"}  # fmt: skip


def run_replaced(conn, settings, row, plan: dict) -> dict:
    changed = [f["path"] for f in plan["files"] if not cleanup._unchanged(f)]
    if changed:
        raise tasks.Stopped(f"{len(changed)} files changed since the plan, nothing deleted: {changed[0]}")
    return deletes.remove_listed(plan)


deletes.kind(DELETE, plan_replaced, run=run_replaced)
