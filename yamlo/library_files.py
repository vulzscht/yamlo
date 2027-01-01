"""The files around an import: which folders are import units, the audio
hash of every file before (the manifest), the check after it against the
move log, the extras a tagger left behind, and the torrents.

  manifest   before an import: every audio file's hash of its audio alone,
             merged by path with the rows already there; normalise's new
             tracks are added from its done.tsv, so a split image's tracks
             are known before they move
  check      after an import: each moved file exists at its destination, is
             gone from its source, has the same audio hash, and (FLAC)
             passes flac -t
  extras     artwork and rip files still in an imported album's source
             folder go to <album>/artwork/ and <album>/rip/, idempotently
  torrents   every .torrent under the roots into the store, by infohash
"""

import concurrent.futures as cf
import csv
import json
import os
import re
import shutil
from collections import Counter
from datetime import UTC, datetime

from .audio import audio_hash, flac_sound
from .beetsplug.keepextras import read_torrent
from .links import inode
from .text import AUDIO_EXTS, SKIP_DIRS, ext_of, junk_name

# CD1, Disc 2, диск 3, and Roman ones: CD I, CD II
DISC_DIR = re.compile(r"^\s*[\[(]?\s*(cd|disc|disk|диск)\s*[-_.]?\s*(\d+|[ivx]{1,4}\b)", re.I)
ART = (".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tif", ".tiff", ".webp", ".pdf")
RIP = (".log", ".cue")


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def walk(roots: list[str], exclude: set[str] = frozenset()):
    for root in roots:
        for dp, dns, fns in os.walk(root):
            dns[:] = [
                d for d in dns if d not in SKIP_DIRS and not d.startswith(".") and os.path.join(dp, d) not in exclude
            ]
            for n in fns:
                if ext_of(n) in AUDIO_EXTS and not junk_name(n) and not n.startswith("."):
                    yield os.path.join(dp, n)


def album_units(roots: list[str], exclude: set[str] = frozenset(), not_albums: set[str] = frozenset(),
                ours: set[tuple[int, int]] = frozenset()):  # fmt: skip
    """(units, roots with loose audio left out, {unit: (hard-linked files, an
    example)} left out).

    Every folder holding audio is a unit; a disc folder (CD1, Disc 2) rolls
    up to its parent; a folder inside another unit is part of it. A root's
    own top level is a unit only when all its audio lies there (an artist
    folder that is one album); audio at the top beside album folders is
    left out, for a person. `not_albums` names roots that are never one. A
    unit holding a hard-linked audio file is left out: that file belongs to
    something else (a seeding torrent), and an import moves and tags. `ours`:
    the inodes a run would copy first (links.py), so a plan counts them in."""
    units, top = set(), set()
    for root in roots:
        for dp, dns, fns in os.walk(root):
            dns[:] = sorted(
                d for d in dns if d not in SKIP_DIRS and not d.startswith(".") and os.path.join(dp, d) not in exclude
            )
            if not any(ext_of(f) in AUDIO_EXTS and not junk_name(f) for f in fns):
                continue
            if dp in roots:
                top.add(dp)
                continue
            unit = os.path.dirname(dp) if DISC_DIR.match(os.path.basename(dp)) else dp
            if unit not in roots:
                units.add(unit)
    loose = []
    for r in sorted(top):
        if os.path.basename(r) in not_albums:
            continue
        if any(u.startswith(r + os.sep) for u in units):
            loose.append(r)
        else:
            units.add(r)
    keep = [u for u in sorted(units) if not any(u.startswith(o + os.sep) for o in units)]
    linked = {}
    for u in keep:
        n, ex = 0, ""
        for dp, _, fns in os.walk(u):
            for f in fns:
                if ext_of(f) in AUDIO_EXTS and not junk_name(f):
                    try:
                        st = os.stat(os.path.join(dp, f))
                        if st.st_nlink > 1 and inode(st) not in ours:
                            n, ex = n + 1, ex or os.path.join(dp, f)
                    except OSError:
                        pass
        if n:
            linked[u] = (n, ex)
    return [u for u in keep if u not in linked], loose, linked


def _hash_row(path: str) -> list:
    kind, h = audio_hash(path)
    return [path, os.path.getsize(path), kind, h]


def manifest(paths: list[str], out_path: str, workers: int = 4, name=lambda p: p) -> int:
    """Hash every path into the manifest (TSV: path, size, kind, hash),
    keeping the rows of other paths already there. Returns the row count.
    `name`: the path a file's row goes under, when that is not where it is."""
    keep = []
    new = {name(p) for p in paths}
    if os.path.exists(out_path):
        with open(out_path, encoding="utf-8") as fh:
            keep = [r for r in csv.reader(fh, delimiter="\t") if r and r[0] != "path" and r[0] not in new]
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    with open(out_path + ".new", "w", encoding="utf-8", newline="") as fh, cf.ThreadPoolExecutor(workers) as ex:
        w = csv.writer(fh, delimiter="\t")
        w.writerow(["path", "size", "kind", "hash"])
        w.writerows(keep)
        n = len(keep)
        for row in ex.map(_hash_row, sorted(set(paths))):
            w.writerow([name(row[0]), *row[1:]])
            n += 1
    os.replace(out_path + ".new", out_path)
    return n


def normalise_outputs(done_tsv: str) -> list[str]:
    """Audio files normalise wrote (its ok rows), for the manifest."""
    out = []
    if not os.path.exists(done_tsv):
        return out
    with open(done_tsv, encoding="utf-8") as fh:
        for r in csv.reader(fh, delimiter="\t"):
            if len(r) > 6 and r[4] == "ok":
                out += [p for p in json.loads(r[6]) if ext_of(p) in AUDIO_EXTS and os.path.exists(p)]
    return out


def read_manifest(path: str) -> dict[str, tuple[str, str]]:
    with open(path, encoding="utf-8") as fh:
        return {r["path"]: (r["kind"], r["hash"]) for r in csv.DictReader(fh, delimiter="\t")}


def read_moves(path: str) -> dict[str, str]:
    """{first source: last destination}: a file moved twice (an import, then
    a rename) counts by its first source and last destination."""
    last: dict[str, str] = {}
    if not os.path.exists(path):
        return last
    with open(path, encoding="utf-8") as fh:
        for r in csv.reader(fh, delimiter="\t"):
            if len(r) >= 4:
                src, dst = r[2], r[3]
                origin = next((o for o, d in last.items() if d == src), src)
                last[origin] = dst
    return last


def check_one(src: str, dst: str, want_kind: str | None, want: str | None) -> list[str]:
    problems = []
    if not os.path.exists(dst):
        return ["destination missing"]
    if os.path.exists(src):
        problems.append("source still there")
    kind, got = audio_hash(dst)
    if want is None:
        problems.append("not in the manifest")
    elif (kind, got) != (want_kind, want):
        problems.append(f"audio differs: {want_kind}:{want} -> {kind}:{got}")
    # an ID3 tag in front of a FLAC, or an end a moment early: the decode
    # accepted it the same way
    if dst.endswith(".flac") and not flac_sound(dst):
        problems.append("flac -t failed")
    return problems


def check(manifest_path: str, moves_path: str, out_path: str, workers: int = 4, moved: dict[str, str] | None = None,
          name=lambda p: p) -> list[tuple[str, str, str]]:  # fmt: skip
    """Every moved file against the manifest; check.tsv lists each with its
    problems ("" when none). `moved`: the moves, when not all of the log's;
    `name`: the path a source had when the manifest was written."""
    man = read_manifest(manifest_path)
    moved = read_moves(moves_path) if moved is None else moved
    rows = []
    with cf.ThreadPoolExecutor(workers) as ex:
        futs = {
            ex.submit(check_one, s, d, *(man.get(s) or man.get(name(s)) or (None, None))): s for s, d in moved.items()
        }
        for f in cf.as_completed(futs):
            s = futs[f]
            rows.append((s, moved[s], "; ".join(f.result())))
    rows.sort()
    with open(out_path, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, delimiter="\t")
        w.writerow(["source", "destination", "problems"])
        w.writerows(rows)
    return rows


def extras(moves_path: str, roots: list[str], log_path: str, apply: bool = True) -> Counter:
    """For every album the move log shows imported from under `roots`, the
    artwork (images, PDF) and rip files (.log, .cue) still in its source
    folder go where filetote would have put them: <album>/artwork/<subpath>,
    <album>/rip/<subpath>. Disc folders of one album keep their folder name
    as the first part of <subpath>, and the album folder above them is swept
    too. A file already there is left; a file under artwork/ or rip/ in the
    source is placed under the same subpath, never nested again (no
    rip/rip). Each move is a row of log_path."""
    prefixes = tuple(r.rstrip(os.sep) + os.sep for r in roots)
    pairs: dict[str, str] = {}
    with open(moves_path, encoding="utf-8") as fh:
        for r in csv.reader(fh, delimiter="\t"):
            if len(r) >= 4 and r[2].startswith(prefixes):
                # the latest import of a folder counts: one taken back and
                # imported again has rows to an album folder that is gone
                pairs[os.path.dirname(r[2])] = os.path.dirname(r[3])
    by_dest = Counter(pairs.values())
    jobs = []
    for src, dest in pairs.items():
        jobs.append((src, dest, os.path.basename(src) if by_dest[dest] > 1 else ""))
        if DISC_DIR.match(os.path.basename(src)):
            jobs.append((os.path.dirname(src), dest, ""))
    counts: Counter = Counter()
    seen = set()
    with open(log_path, "a", encoding="utf-8", newline="") as log:
        w = csv.writer(log, delimiter="\t")
        for root, dest, prefix in jobs:
            if (root, dest) in seen or not os.path.isdir(root) or not os.path.isdir(dest):
                continue
            seen.add((root, dest))
            for dp, dns, fns in os.walk(root):
                rel = os.path.relpath(dp, root)
                # a subfolder with audio of its own is another album (or a disc,
                # swept as its own root)
                if rel != "." and any(ext_of(f) in AUDIO_EXTS for f in fns):
                    dns[:] = []
                    continue
                dns[:] = [d for d in dns if not d.startswith((".", "@")) and not DISC_DIR.match(d)]
                for f in fns:
                    low = f.lower()
                    kind = "artwork" if low.endswith(ART) else "rip" if low.endswith(RIP) else None
                    if not kind or f.startswith("."):
                        continue
                    parts = [] if rel == "." else rel.split(os.sep)
                    if parts and parts[0] == kind:  # already placed once: not rip/rip
                        parts = parts[1:]
                    t = os.path.normpath(os.path.join(dest, kind, prefix, *parts, f))
                    if os.path.exists(t):
                        counts["already there"] += 1
                        continue
                    if apply:
                        os.makedirs(os.path.dirname(t), exist_ok=True)
                        os.rename(os.path.join(dp, f), t)
                        w.writerow([now(), kind, os.path.join(dp, f), t])
                    counts["moved" if apply else "would move"] += 1
    return counts


def torrents(roots: list[str], store: str) -> Counter:
    """Every .torrent under the roots copied into the store as
    <infohash>.torrent, indexed with no album when the import did not link
    it to one; nothing is moved or deleted."""
    os.makedirs(store, exist_ok=True)
    index = os.path.join(store, "index.tsv")
    linked = set()
    if os.path.exists(index):
        with open(index, encoding="utf-8") as fh:
            linked = {r[1] for r in csv.reader(fh, delimiter="\t") if len(r) > 4 and r[4]}
    counts: Counter = Counter()
    with open(index, "a", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, delimiter="\t")
        store_abs = os.path.abspath(store)
        for root in roots:
            for dp, dns, fns in os.walk(root):
                dns[:] = [d for d in dns if os.path.abspath(os.path.join(dp, d)) != store_abs]
                for f in fns:
                    if not f.lower().endswith(".torrent"):
                        continue
                    p = os.path.join(dp, f)
                    t = read_torrent(p)
                    if not t:
                        counts["unreadable"] += 1
                        continue
                    h, name, _ = t
                    target = os.path.join(store, f"{h}.torrent")
                    if h in linked:
                        counts["linked to an album"] += 1
                    elif os.path.exists(target):
                        counts["already copied"] += 1
                    else:
                        shutil.copy2(p, target)
                        w.writerow([now(), h, f, name, "", "", "", p])
                        counts["copied, no album"] += 1
    return counts


def park(units: list[str], src: str, share_root: str, inbox: str, log_path: str, apply: bool = True) -> Counter:
    """What the tagger did not take moves to <inbox>/<its path under the
    share root>, so the artist folder empties; a .torrent goes with it when
    its content (the folder it names, beside it) is or holds such an album,
    so a torrent keeps its place beside its content. A destination that
    exists already is refused before anything moves. Each move is a row of
    log_path ("album" / "torrent", from, to)."""
    moves = [("album", u) for u in units]
    unit_set = set(units)
    for dp, _, fns in os.walk(src):
        for f in fns:
            if not f.lower().endswith(".torrent"):
                continue
            p = os.path.join(dp, f)
            t = read_torrent(p)
            content = os.path.join(dp, t[1]) if t and t[1] else dp
            if any(u == content or u.startswith(content + os.sep) for u in unit_set) and not any(
                p.startswith(u + os.sep) for u in unit_set
            ):
                moves.append(("torrent", p))
    plan = [(k, p, os.path.join(inbox, os.path.relpath(p, share_root))) for k, p in moves]
    there = [d for _, _, d in plan if os.path.exists(d)]
    if there:
        raise FileExistsError(f"park: {len(there)} destinations exist already, e.g. {there[0]}")
    counts: Counter = Counter()
    with open(log_path, "a", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, delimiter="\t")
        for kind, p, dst in plan:
            if apply:
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                os.rename(p, dst)
            w.writerow([now(), kind if apply else f"would park {kind}", p, dst])
            counts[kind] += 1
    return counts


CLUTTER_FILES = {".ds_store", "thumbs.db", "desktop.ini"}
CLUTTER_DIRS = {"@eaDir"}


def clutter(name: str) -> bool:
    return name.lower() in CLUTTER_FILES or name.startswith("._") or "@syno" in name


def has_audio(path: str) -> bool:
    for _, dns, fns in os.walk(path):
        dns[:] = [d for d in dns if d not in CLUTTER_DIRS]
        if any(ext_of(n) in AUDIO_EXTS and not junk_name(n) for n in fns):
            return True
    return False


def bare(folder: str) -> list[str] | None:
    """What a folder holds when that is system clutter at most; None when
    there is more in it."""
    try:
        entries = os.listdir(folder)
    except OSError:
        return None
    ok = all(
        (e in CLUTTER_DIRS and os.path.isdir(os.path.join(folder, e)))
        or (clutter(e) and os.path.isfile(os.path.join(folder, e)))
        for e in entries
    )
    return entries if ok else None


def drop_bare(folder: str) -> list[str] | None:
    """A bare folder goes, clutter and all; what was in it, or None when it
    stays."""
    entries = bare(folder)
    if entries is not None:
        for e in entries:
            q = os.path.join(folder, e)
            shutil.rmtree(q) if os.path.isdir(q) else os.remove(q)
        os.rmdir(folder)
    return entries


def tidy(roots: list[str], store: str, out_dir: str, apply: bool = True, delete_torrents: bool = False) -> Counter:
    """Empty folders and left-over .torrent files under the roots.

    empty    a folder whose files are all OS clutter, and whose subfolders
             are empty too, goes, clutter and all (the roots themselves
             stay). There is nothing in them, so `apply` does this.
             tidy-empty.tsv lists each.
    torrent  a .torrent whose copy is in the store (<infohash>.torrent) is
             redundant, unless its content (the folder it names, beside it)
             still holds audio, or it lies in a folder that does: the
             tagger links a torrent to an album by where it lies, so it
             stays until that album is imported. tidy-torrents.tsv lists
             each; they are deleted only with `delete_torrents`, which a
             person runs.
    """
    removed, rows = [], []
    for root in roots:
        if not os.path.isdir(root):
            continue
        # bottom-up, so a folder emptied by removing its children goes too
        for dp, _, fns in os.walk(root, topdown=False):
            for f in fns:
                if not f.lower().endswith(".torrent"):
                    continue
                p = os.path.join(dp, f)
                t = read_torrent(p)
                if not t:
                    rows.append(["unreadable", p, "", ""])
                    continue
                h, name, _ = t
                stored = os.path.join(store, f"{h}.torrent")
                content = os.path.join(dp, name) if name else dp
                if not os.path.exists(stored) or (read_torrent(stored) or [None])[0] != h:
                    rows.append(["not-in-store", p, h, name])
                elif (os.path.isdir(content) and has_audio(content)) or (not os.path.exists(content) and has_audio(dp)):
                    rows.append(["content-waits", p, h, name])
                else:
                    rows.append(["redundant", p, h, name])
            if dp == root:
                continue
            entries = drop_bare(dp) if apply else bare(dp)
            if entries is not None:
                removed.append([dp, " ".join(sorted(entries))])
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "tidy-empty.tsv"), "a", encoding="utf-8", newline="") as fh:
        csv.writer(fh, delimiter="\t").writerows([[now(), "removed" if apply else "would remove", *r] for r in removed])
    if delete_torrents:
        for r in rows:
            if r[0] == "redundant" and os.path.exists(r[1]):
                os.remove(r[1])
                r[0] = "deleted"
    with open(os.path.join(out_dir, "tidy-torrents.tsv"), "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, delimiter="\t")
        w.writerow(["status", "path", "infohash", "content"])
        w.writerows(sorted(rows))
    counts = Counter(r[0] for r in rows)
    counts["empty folders" if apply else "empty folders, would remove"] = len(removed)
    return counts
