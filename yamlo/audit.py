"""Audit: where every audio file an artist's import started from is now,
read from the files and the import's own logs, never from the cards.

The trail, per artist (its state folder in the work dir):
- beets/manifest.tsv   every audio file at the start (after normalise);
- parked.tsv           album folders moved from the source to the inbox;
- gathered.tsv         disc folders gathered into one (and put back); an
                       earlier tool's, for every artist, in the work dir;
- beets/moves.tsv      every move into the library (the first pass and the
                       imports from /review): source, destination, item id;
- <work>/rematch/*/moves.tsv  later moves of library files by a re-match;
- <work>/doubles/quarantined.tsv  library albums moved to the quarantine;
- undone.tsv           imports undone: library files moved back to the inbox;
- alac-twins*.tsv      ALACs removed beside a FLAC (the artist's, and the
                       work dir's for the inbox);
- beets/check.tsv      the import check's findings per moved file;
- normalise/done.tsv   cue images split into tracks;
and app.db's deletes that ran, the review cards, and beets' library.db.

Each file ends in one place: in the library (beets has it), in the library
folder but not in beets, waiting in review, in quarantine, deleted, removed
as an ALAC twin, left in the source, a cue image split into tracks (its .cue
in the album's rip/ or beside the tracks in the inbox), a copy replaced by
such an image's tracks, or MISSING (none of these: the alarm).

Some steps left no log; the audit finds their files by their audio:
- a library file renamed, or moved by the first pass with no line in
  moves.tsv: matched by the manifest's audio hash among the beets items in
  the folder it was moved to, or the folders its folder's other files went;
- an ALAC swapped in the library for its FLAC twin, both in the manifest:
  the library FLAC is the FLAC's (the swap logged its audio MD5), the ALAC
  was removed as a twin;
- a cue image split into tracks in the inbox or the library, its folder's
  other audio (an ALAC rip of the same release) removed: the image's folder
  holds exactly as many tracks as the copies that are gone.
Files are grouped by their release folder under the artist's source folder;
each folder gets one plain status. Findings: missing files, library albums
missing discs or tracks, review cards whose status disagrees with where
their files are, leftovers in the source, and the import check's findings.

The audit reads only; it writes its result to app.db (`audits`)."""

import csv
import glob
import json
import os
import sqlite3
from collections import Counter, defaultdict
from pathlib import Path

from . import db, library, tasks
from .audio import audio_hash
from .picks import read_tsv, under
from .pipeline import work_dir
from .text import AUDIO_EXTS, ext_of
from .wholes import store as wholes

KIND = "audit"
SCHEDULE_MINUTES = 24 * 60
LOOSE = "(files in the artist folder)"
# not artists: the work dir's own folders
NOT_ARTISTS = {"_inbox", "doubles", "rematch", "covers", "intake", "deletes"}

WORDS = {
    "library": "in the library",
    "library-folder": "in the library folder, not in beets",
    "review": "waiting in review",
    "quarantine": "in quarantine",
    "deleted": "deleted",
    "alac-twin": "removed as an ALAC twin",
    "source": "left in the source",
    "image": "a cue image, split into tracks",
    "replaced": "replaced by a cue image's tracks",
    "missing": "MISSING",
}
# the same, short (the list of artists)
SHORT = {"library": "library", "library-folder": "not in beets", "review": "review", "quarantine": "quarantine",
         "deleted": "deleted", "alac-twin": "ALAC twin", "source": "source", "image": "cue image",
         "replaced": "replaced by image", "missing": "MISSING"}  # fmt: skip
# the findings, worst first
SEVERITY = ("missing", "card", "incomplete", "check", "leftovers")

csv.field_size_limit(1 << 30)


def configured(settings) -> bool:
    return bool(settings.music_root and settings.beets_library)


# --- what every artist shares: beets, deletes, quarantine, re-matches, cards -----------


class Shared:
    """Read once per audit run."""

    def __init__(self, conn, settings):
        self.settings = settings
        self.work = work_dir(settings)
        self.lib_dir = str(settings.library_dir or "")
        self.inbox = str(settings.inbox_dir or "")
        self.items: dict[int, dict] = {}
        self.by_path: dict[str, int] = {}
        self.by_dir: dict[str, list[int]] = defaultdict(list)
        self.by_album: dict[int, list[dict]] = defaultdict(list)
        self.albums: dict[int, dict] = {}
        self.by_mbid: dict[str, int] = {}
        self._beets()
        self._wholes(conn)
        self.deleted = self._deleted(conn)
        self.quarantine = [(r[2], r[3]) for r in read_tsv(os.path.join(self.work, "doubles", "quarantined.tsv"))
                           if len(r) >= 4 and r[1] == "album"]  # fmt: skip
        self.rematch = self._rematch()
        self.twins, self.swapped, self.swap_md5 = _twins(
            glob.glob(os.path.join(glob.escape(self.work), "alac-twins*.tsv"))
        )
        # an earlier tool's gathers, for every artist: time, new, old
        self.gathered = [(r[0], "gather", r[1], r[2]) for r in read_tsv(os.path.join(self.work, "gathered.tsv"))
                         if len(r) == 3]  # fmt: skip
        self.cards = {r["folder"]: dict(r) for r in conn.execute(
            "SELECT a.id, a.folder, a.rel, a.artist_folder, a.name, a.status, a.updated,"
            " p.value AS pick, p.who AS pick_who, p.at AS pick_at"
            " FROM albums a LEFT JOIN picks p ON p.album_id = a.id")}  # fmt: skip
        self.freed = {r["target"]: dict(r) for r in conn.execute(
            "SELECT id, target, ran_by, ran_at FROM deletes"
            " WHERE kind = 'free-originals' AND state = 'ran'")}  # fmt: skip
        self.artists = {r["name"]: dict(r) for r in conn.execute("SELECT name, status, note FROM artists")}

    def _beets(self) -> None:
        path = self.settings.beets_library
        if not path or not Path(path).is_file():
            raise tasks.Stopped("no beets library: set YAMLO_BEETS_LIBRARY")
        b = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True, timeout=10)
        try:
            b.row_factory = sqlite3.Row
            icols = {r[1] for r in b.execute("PRAGMA table_info(items)")}
            acols = {r[1] for r in b.execute("PRAGMA table_info(albums)")}
            want = [c for c in ("disc", "disctotal", "track", "tracktotal") if c in icols]
            for r in b.execute(f"SELECT {', '.join(['id', 'album_id', 'path', *want])} FROM items"):
                it = {"id": int(r["id"]), "album": r["album_id"], "path": library.path_of(r["path"], self.lib_dir)}
                for c in want:
                    it[c] = int(r[c] or 0)
                self.items[it["id"]] = it
                self.by_path[it["path"]] = it["id"]
                self.by_dir[os.path.dirname(it["path"])].append(it["id"])
                if it["album"] is not None:
                    self.by_album[int(it["album"])].append(it)
            names = [c for c in ("album", "albumartist", "year", "mb_albumid") if c in acols]
            for r in b.execute(f"SELECT {', '.join(['id', *names])} FROM albums"):
                a = {"id": int(r["id"]), **{c: r[c] for c in names}}
                self.albums[a["id"]] = a
                if a.get("mb_albumid"):
                    self.by_mbid[a["mb_albumid"]] = a["id"]
        finally:
            b.close()

    def _wholes(self, conn) -> None:
        """The albums kept as whole discs: a file is an item, with an id no
        item of beets has."""
        n = 0
        for a in wholes.all_there(conn):
            aid = wholes.public(a["id"])
            self.albums[aid] = {"id": aid, "album": a["album"], "albumartist": a["albumartist"], "year": a["year"]}
            if a["release_id"]:
                self.by_mbid.setdefault(a["release_id"], aid)
            for p in wholes.files(a):
                n -= 1
                it = self.items[n] = {"id": n, "album": aid, "path": p}
                self.by_path[p] = n
                self.by_dir[os.path.dirname(p)].append(n)
                self.by_album[aid].append(it)

    def _deleted(self, conn) -> dict[str, dict]:
        out = {}
        for r in conn.execute("SELECT id, kind, plan, ran_by, ran_at FROM deletes WHERE state = 'ran'"):
            for f in json.loads(r["plan"] or "{}").get("files", []):
                out[f["path"]] = {"delete": r["id"], "kind": r["kind"], "by": r["ran_by"], "at": r["ran_at"]}
        return out

    def _rematch(self) -> dict[str, str]:
        """{library path: where a re-match moved it}, chained in task order."""
        root = os.path.join(self.work, "rematch")
        out: dict[str, str] = {}
        if not os.path.isdir(root):
            return out
        for d in sorted(os.listdir(root), key=lambda n: (not n.isdigit(), int(n) if n.isdigit() else 0, n)):
            for r in read_tsv(os.path.join(root, d, "moves.tsv")):
                if len(r) >= 4 and r[2] != r[3]:
                    out[r[2]] = r[3]
        return out

    def follow(self, path: str) -> str:
        for _ in range(50):
            if path not in self.rematch:
                break
            path = self.rematch[path]
        return path

    def card_of(self, path: str) -> dict | None:
        d = path
        while d and d != os.sep and under(d, self.inbox):
            if d in self.cards:
                return self.cards[d]
            d = os.path.dirname(d)
        return None


def _twins(paths: list[str]) -> tuple[set[str], dict[str, str], dict[str, str]]:
    """The ALACs the logs say were deleted beside a FLAC, the library ALACs
    swapped for their FLAC twin ({ALAC: FLAC}), and the audio MD5 each swap
    logged ({ALAC: md5})."""
    rows = [r for p in paths for r in read_tsv(p) if len(r) >= 4]
    swaps = [r for r in rows if r[1] == "swapped"]
    md5 = {r[2]: r[4].removeprefix("MD5=").strip().lower() for r in swaps if len(r) > 4 and r[4].startswith("MD5=")}
    return {r[2] for r in rows if r[1] in ("deleted", "marked")}, {r[2]: r[3] for r in swaps}, md5


def artists(settings) -> list[str]:
    """The artists with an import trail (a manifest) in the work dir."""
    w = work_dir(settings)
    if not os.path.isdir(w):
        return []
    return sorted(n for n in os.listdir(w)
                  if n not in NOT_ARTISTS and os.path.isfile(os.path.join(w, n, "beets", "manifest.tsv")))  # fmt: skip


# --- one artist -----------------------------------------------------------------------------


def _moves(path: str) -> dict[str, dict]:
    """{first source: {to, item, at}}: a file moved twice counts by its first
    source and last destination (as library_files.read_moves)."""
    out: dict[str, dict] = {}
    origin_of: dict[str, str] = {}
    for r in read_tsv(path):
        if len(r) < 4 or r[1] not in ("item_moved", "item_copied", "item_linked", "item_hardlinked", "item_reflinked"):
            continue
        src, dst = r[2], r[3]
        origin = origin_of.pop(src, src)
        item = int(r[4]) if len(r) > 4 and r[4].isdigit() else out.get(origin, {}).get("item")
        out[origin] = {"to": dst, "item": item, "at": r[0]}
        origin_of[dst] = origin
    return out


def _forward(path: str, parked: list[tuple[str, str]], gathered: list[tuple[str, str, str]]) -> list[str]:
    """Every path the file had: its source, the inbox after parking, each
    gather (and put back) in turn."""
    seen = [path]
    for src, dst in parked:
        if under(path, src):
            path = dst + path[len(src) :]
            seen.append(path)
            break
    for op, new, old in gathered:
        if op == "gather" and under(path, old):
            path = new + path[len(old) :]
            seen.append(path)
        elif op == "ungather" and under(path, new):
            path = old + path[len(new) :]
            seen.append(path)
    return seen


def _source_root(settings, artist: str, paths: list[str]) -> str:
    root = os.path.join(str(settings.music_root or ""), artist)
    if not paths or sum(under(p, root) for p in paths) * 2 >= len(paths):
        return root
    try:
        return os.path.commonpath(paths)
    except ValueError:
        return root


def _folder_of(path: str, root: str) -> str:
    if not under(path, root):
        return os.path.dirname(path)
    rel = os.path.relpath(path, root)
    return rel.split(os.sep)[0] if os.sep in rel else LOOSE


def place_of(sh: Shared, path: str, seen: list[str], moved: dict | None, twins: set[str],
             swapped: dict[str, str]) -> dict:  # fmt: skip
    """Where one file is now."""
    f: dict = {}
    if moved:
        dst = sh.follow(moved["to"])
        if dst not in sh.by_path and dst in swapped:
            f.update(swapped=True, alac=dst)
            dst = sh.follow(swapped[dst])  # an ALAC swapped for its FLAC twin
        iid = sh.by_path.get(dst)
        if iid is None and moved.get("item") in sh.items and os.path.exists(sh.items[moved["item"]]["path"]):
            iid = moved["item"]  # beets moved it since (a rename, a new album artist)
        if iid is not None:
            it = sh.items[iid]
            return {"place": "library", "now": it["path"], "album": it["album"], "item": iid, **f}
        if os.path.exists(dst):
            return {"place": "library-folder", "now": dst}
        for frm, to in sh.quarantine:
            if under(dst, frm) and os.path.exists(to + dst[len(frm) :]):
                return {"place": "quarantine", "now": to + dst[len(frm) :]}
        if dst in sh.deleted:
            return {"place": "deleted", "now": dst, **sh.deleted[dst]}
        f["was"] = dst
    last = seen[-1]
    if last != path and os.path.exists(last):
        return {"place": "review", "now": last, **f}
    if os.path.exists(path):
        return {"place": "source", "now": path, **f}
    for p in reversed(seen):
        if p in sh.deleted:
            return {"place": "deleted", "now": p, **sh.deleted[p], **f}
        if p in twins:
            return {"place": "alac-twin", "now": p, **f}
    return {"place": "missing", "now": "", **f}


def _swapped(files: list[dict], hashes: dict[str, tuple[str, str]], md5s: dict[str, str]) -> None:
    """An ALAC imported, then swapped in the library for its FLAC twin: when
    that FLAC is in the manifest too (the audio MD5 the swap logged), the
    library FLAC is that file's, and the ALAC was removed as a twin."""
    lost = {h: f for f in files if f["place"] == "missing"
            for kind, h in [hashes.get(f["src"], ("", ""))] if kind == "flac-md5"}  # fmt: skip
    for f in files:
        twin = lost.pop(md5s.get(f.get("alac", ""), ""), None) if f.get("swapped") else None
        if twin is None:
            continue
        twin.update(place="library", now=f["now"], album=f.get("album"), item=f.get("item"), twin_of=f["src"])
        f.update(place="alac-twin", now=f["alac"])
        f.pop("album", None)
        f.pop("item", None)


def _renamed(sh: Shared, files: list[dict], hashes: dict[str, tuple[str, str]]) -> None:
    """A file not where the logs say: renamed in the library with no log (a
    re-number, a new match), or moved by the first pass with no line in the
    move log. The beets items no other file is at, in the folder it was moved
    to (then, with no move logged, the folders its folder's other files went),
    are matched by the audio hash the manifest took."""
    lost = defaultdict(list)
    for f in files:
        if f["place"] == "missing" and f.get("was") and os.path.isdir(os.path.dirname(f["was"])):
            lost[os.path.dirname(f["was"])].append(f)
    _match(sh, files, hashes, lost, renamed=True)
    went = defaultdict(set)
    for f in files:
        if f["place"] == "library":
            went[os.path.dirname(f["src"])].add(os.path.dirname(f["now"]))
    lost = defaultdict(list)
    for f in files:
        if f["place"] == "missing" and not f.get("was"):
            for d in sorted(went.get(os.path.dirname(f["src"]), ())):
                lost[d].append(f)
    _match(sh, files, hashes, lost, unlogged=True)


def _match(sh: Shared, files: list[dict], hashes: dict[str, tuple[str, str]], lost: dict[str, list[dict]],
           **how: bool) -> None:  # fmt: skip
    if not lost:
        return
    taken = {f["now"] for f in files if f["place"] == "library"}
    for d, fs in lost.items():
        want = {hashes[f["src"]]: f for f in fs if f["place"] == "missing"
                and hashes.get(f["src"], ("error",))[0] not in ("error", "empty")}  # fmt: skip
        for iid in sh.by_dir.get(d, []):
            it = sh.items[iid]
            if it["path"] in taken or not want or not os.path.exists(it["path"]):
                continue
            try:
                got = audio_hash(it["path"])
            except OSError:
                continue
            f = want.pop(got, None)
            if f is not None:
                f.update(place="library", now=it["path"], album=it["album"], item=iid, **how)
                taken.add(it["path"])


def _converted(sh: Shared, files: list[dict], seens: dict[str, list[str]]) -> None:
    """A missing file with a file of the same name and another audio
    extension where it last was: converted there with no log."""
    for f in files:
        if f["place"] != "missing":
            continue
        for p in reversed(seens[f["src"]]):
            stem, own = os.path.splitext(p)
            d = os.path.dirname(p)
            if not os.path.isdir(d):
                continue
            base = os.path.basename(stem)
            other = next((os.path.join(d, n) for n in sorted(os.listdir(d))
                          if os.path.splitext(n)[0] == base and n != os.path.basename(p)
                          and ext_of(n) in AUDIO_EXTS), None)  # fmt: skip
            if other:
                where = "review" if under(other, sh.inbox) else ("source" if p == f["src"] else "library-folder")
                f.update(place=where, now=other, converted=True)
                break


def _images(files: list[dict], seens: dict[str, list[str]], moved_dirs: dict[str, set[str]]) -> None:
    """A missing file whose .cue went into the rip/ of an album the files of
    its folder were moved into, or is still in a folder it was in (split in
    the inbox, the tracks waiting there): a cue image split into tracks; no
    log says where the image itself went."""
    for f in files:
        if f["place"] != "missing":
            continue
        stem = os.path.splitext(os.path.basename(f["src"]))[0]
        dirs = {d for p in seens[f["src"]] for d in moved_dirs.get(os.path.dirname(p), ())}
        cues = [os.path.join(d, "rip", stem + ".cue") for d in sorted(dirs)]
        cues += [os.path.join(os.path.dirname(p), stem + ".cue") for p in reversed(seens[f["src"]])]
        cue = next((c for c in cues if os.path.exists(c)), None)
        if cue:
            f.update(place="image", now=cue)


def _replaced(files: list[dict]) -> None:
    """The other audio of a folder whose cue image was split into tracks, gone
    with no log (an ALAC rip of the same release, dropped for the image's
    tracks): replaced, when the image's folder (the album folder above its
    rip/) holds exactly as many tracks no other file is at as are gone."""
    taken = {f["now"] for f in files if f["now"]}
    by_dir: dict[str, list[dict]] = defaultdict(list)
    for f in files:
        by_dir[os.path.dirname(f["src"])].append(f)
    for fs in by_dir.values():
        lost = [f for f in fs if f["place"] == "missing"]
        for img in [f for f in fs if f["place"] == "image"] if lost else []:
            d = os.path.dirname(img["now"])
            d = os.path.dirname(d) if os.path.basename(d) == "rip" else d
            tracks = [n for n in os.listdir(d) if ext_of(n) in AUDIO_EXTS and os.path.join(d, n) not in taken]
            if len(tracks) == len(lost):
                for f in lost:
                    f.update(place="replaced", now=d, image=img["src"])
                break


def _leftovers(folder: str, known: set[str]) -> dict:
    """What is left in a source folder: the audio no manifest names, the
    rest by extension."""
    audio, other = [], Counter()
    if not os.path.isdir(folder):
        return {}
    for dp, _, fns in os.walk(folder):
        for n in fns:
            p = os.path.join(dp, n)
            if ext_of(n) in AUDIO_EXTS:
                if p not in known:
                    audio.append(os.path.relpath(p, folder))
            else:
                other[ext_of(n) or "(no extension)"] += 1
    out = {}
    if audio:
        out["audio"] = sorted(audio)
    if other:
        out["other"] = dict(other.most_common())
    return out


def _incomplete(sh: Shared, album_ids: set[int]) -> list[dict]:
    """Library albums missing discs or tracks, by beets' totals. Tracks are
    numbered per disc (the numbers repeat across discs) or across the album."""
    out = []
    for aid in sorted(album_ids):
        items = sh.by_album.get(aid, [])
        if not items or "disc" not in items[0]:
            continue
        discs = defaultdict(list)
        for it in items:
            discs[it["disc"] or 1].append(it)
        total = max(it["disctotal"] for it in items) or 1
        no_disc = sorted(set(range(1, total + 1)) - set(discs))
        numbers = [it["track"] for it in items]
        per_disc = len(set(numbers)) < len(numbers)
        short = []
        if per_disc:
            for d, its in sorted(discs.items()):
                want, have = max(it["tracktotal"] for it in its), {it["track"] for it in its}
                if want and len(have) < want:
                    short.append({"disc": d, "have": len(have), "of": want})
        else:
            want, have = max(it["tracktotal"] for it in items), set(numbers)
            if want and len(have) < want:
                short.append({"disc": None, "have": len(have), "of": want})
        if no_disc or short:
            a = sh.albums.get(aid, {})
            out.append({"album": aid, "name": a.get("album") or "", "year": a.get("year") or "",
                        "discs": len(discs), "of": total, "missing_discs": no_disc, "short": short,
                        "folder": os.path.dirname(items[0]["path"])})  # fmt: skip
    return out


def audit_artist(sh: Shared, artist: str) -> dict:
    st = os.path.join(sh.work, artist)
    man = [r[0] for r in read_tsv(os.path.join(st, "beets", "manifest.tsv")) if r and r[0] != "path"]
    parked = [(r[2], r[3]) for r in read_tsv(os.path.join(st, "parked.tsv")) if len(r) >= 4 and r[1] == "album"]
    own = [(r[0], r[1], r[2], r[3]) for r in read_tsv(os.path.join(st, "gathered.tsv")) if len(r) >= 4]
    gathered = [(op, new, old) for _, op, new, old in sorted(own + sh.gathered, key=lambda r: r[0])]
    moves = _moves(os.path.join(st, "beets", "moves.tsv"))
    undone = {r[2]: r[0] for r in read_tsv(os.path.join(st, "undone.tsv")) if len(r) >= 4}
    gone, swapped, md5 = _twins(glob.glob(os.path.join(glob.escape(st), "alac-twins*.tsv")))
    twins, swapped, swap_md5 = sh.twins | gone, {**sh.swapped, **swapped}, {**sh.swap_md5, **md5}
    checked = {r[0]: r[2] for r in read_tsv(os.path.join(st, "beets", "check.tsv")) if len(r) >= 3 and r[0] != "source"}
    root = _source_root(sh.settings, artist, man)

    files, seens = [], {}
    for path in man:
        seen = seens[path] = _forward(path, parked, gathered)
        # the latest move of any path it had (an import undone and done again moved it twice)
        moved = max((moves[p] for p in seen if p in moves), key=lambda m: m["at"], default=None)
        if moved and undone.get(moved["to"], "") > moved["at"]:
            moved = None  # undone: back in the inbox
        f = {"src": path, **place_of(sh, path, seen, moved, twins, swapped)}
        # the cards were made for the folders as they were parked: the earliest inbox path first
        card = next((c for c in (sh.card_of(p) for p in seen[1:]) if c), None)
        if card:
            f["card"] = card["id"]
        if checked.get(path):
            f["check"] = checked[path]
        f["folder"] = _folder_of(path, root)
        files.append(f)

    hashes = {r[0]: (r[2], r[3]) for r in read_tsv(os.path.join(st, "beets", "manifest.tsv"))
              if len(r) >= 4 and r[0] != "path"}  # fmt: skip
    _swapped(files, hashes, swap_md5)
    _renamed(sh, files, hashes)
    moved_dirs = defaultdict(set)
    for r in read_tsv(os.path.join(st, "beets", "moves.tsv")):
        if len(r) >= 4:
            moved_dirs[os.path.dirname(r[2])].add(os.path.dirname(r[3]))
    _images(files, seens, moved_dirs)
    _converted(sh, files, seens)
    _replaced(files)

    # folders: every one in the manifest, and every one still in the source
    by_folder: dict[str, list[dict]] = defaultdict(list)
    for f in files:
        by_folder[f["folder"]].append(f)
    if os.path.isdir(root):
        for n in os.listdir(root):
            by_folder.setdefault(n if os.path.isdir(os.path.join(root, n)) else LOOSE, [])
    splits = Counter()
    for r in read_tsv(os.path.join(st, "normalise", "done.tsv")):
        if len(r) > 4 and r[1] == "split" and r[4] == "ok":
            splits[_folder_of(os.path.join(r[2], r[3]), root)] += 1
    known = set(man)
    cards_by_id = {c["id"]: c for c in sh.cards.values()}
    folders = []
    for name in sorted(by_folder, key=str.casefold):
        fs = by_folder[name]
        n = Counter(f["place"] for f in fs)
        path = root if name == LOOSE else (os.path.join(root, name) if not os.path.isabs(name) else name)
        if name == LOOSE:
            left = {}
            if os.path.isdir(root):
                loose = [os.path.join(root, x) for x in os.listdir(root) if os.path.isfile(os.path.join(root, x))]
                other = Counter(ext_of(p) or "(no extension)" for p in loose if ext_of(p) not in AUDIO_EXTS)
                audio = sorted(os.path.basename(p) for p in loose if ext_of(p) in AUDIO_EXTS and p not in known)
                left = {k: v for k, v in (("audio", audio), ("other", dict(other))) if v}
        else:
            left = _leftovers(path, known)
        albums = sorted({f["album"] for f in fs if f.get("album") is not None})
        cards = sorted({f["card"] for f in fs if f.get("card")})
        folders.append(
            {
                "name": name,
                "status": folder_status(n, left),
                "counts": dict(n),
                "files": len(fs),
                "albums": [
                    {
                        "id": a,
                        "name": sh.albums.get(a, {}).get("album") or "",
                        "folder": os.path.dirname(sh.by_album[a][0]["path"]) if sh.by_album.get(a) else "",
                    }
                    for a in albums
                ],  # fmt: skip
                "cards": [
                    {
                        "id": c,
                        "status": cards_by_id[c]["status"],
                        "name": cards_by_id[c]["name"] or os.path.basename(cards_by_id[c]["folder"]),
                    }
                    for c in cards
                    if c in cards_by_id
                ],  # fmt: skip
                "split": splits.get(name, 0),
                "leftovers": left,
            }
        )

    findings = []
    lost = [f for f in files if f["place"] == "missing"]
    if lost:
        findings.append({"kind": "missing", "text": f"{len(lost)} file(s) are nowhere: not in the library, the inbox,"
                         " the source, a delete that ran or the quarantine",
                         "files": [f["src"] for f in lost[:200]]})  # fmt: skip
    findings += card_findings(sh, artist, files)
    lib_albums = {f["album"] for f in files if f["place"] == "library" and f.get("album") is not None}
    for a in _incomplete(sh, lib_albums):
        parts = []
        if a["missing_discs"]:
            parts.append(f"{a['discs']} of {a['of']} discs (missing {', '.join(map(str, a['missing_discs']))})")
        for x in a["short"][:10]:
            where = f"disc {x['disc']}: " if x["disc"] is not None else ""
            parts.append(f"{where}{x['have']} of {x['of']} tracks")
        findings.append({"kind": "incomplete", "album": a["album"], "folder": a["folder"],
                         "text": f"{a['name']} ({a['year']}): " + "; ".join(parts)})  # fmt: skip
    bad = [f for f in files if f.get("check")]
    if bad:
        findings.append({"kind": "check", "text": f"the import check found problems in {len(bad)} file(s)",
                         "files": [f"{f['src']}: {f['check']}" for f in bad[:200]]})  # fmt: skip
    only_left = [d for d in folders if d["leftovers"].get("other") and not d["leftovers"].get("audio")
                 and not d["counts"].get("source")]  # fmt: skip
    if only_left:
        exts = Counter()
        for d in only_left:
            exts.update(d["leftovers"]["other"])
        a = sh.artists.get(artist, {})
        freed = sh.freed.get(artist)
        how = (
            f"free-originals ran (delete {freed['id']}, {freed['ran_at']})"
            if freed
            else "the originals were freed by an earlier tool (the artist is freed)"
            if a.get("status") == "freed"
            else f"free-originals has not run (the artist is {a.get('status') or 'not in the queue'})"
        )
        findings.append({"kind": "leftovers", "folders": [d["name"] for d in only_left],
                         "text": f"{len(only_left)} source folder(s) hold no audio, only "
                                 + ", ".join(f"{v} {k}" for k, v in exts.most_common()) + f"; {how}"})  # fmt: skip

    n = Counter(f["place"] for f in files)
    counts = {k: n[k] for k in WORDS if n.get(k)}  # in one order on every page
    kinds = Counter(x["kind"] for x in findings)
    worst = next((k for k in SEVERITY if kinds.get(k)), "")
    summary = {"files": len(files), "places": counts, "folders": len(folders),
               "folder_status": dict(Counter(d["status"] for d in folders)), "findings": dict(kinds),
               "worst": worst, "source": root,
               "artist_status": sh.artists.get(artist, {}).get("status", "")}  # fmt: skip
    return {"artist": artist, "summary": summary, "folders": folders, "findings": findings, "files": files}


def folder_status(n: Counter, left: dict) -> str:
    total = sum(n.values())
    if n.get("missing"):
        return f"MISSING {n['missing']} of {total}"
    if total == 0:
        return "leftovers only" if left else "empty"
    lib = n.get("library", 0)
    if lib == total:
        return "in the library"
    rest = [f"{v} {WORDS[k]}" for k, v in n.most_common() if k != "library"]
    if lib:
        return f"partly in the library ({lib} of {total}); " + ", ".join(rest)
    if len(n) == 1:
        return WORDS[next(iter(n))]
    return ", ".join(rest)


def card_findings(sh: Shared, artist: str, files: list[dict]) -> list[dict]:
    """Review cards whose status disagrees with where their files are."""
    by_card: dict[str, list[dict]] = defaultdict(list)
    for f in files:
        if f.get("card"):
            by_card[f["card"]].append(f)
    cards = {c["id"]: c for c in sh.cards.values()}
    out = []
    for cid, fs in sorted(by_card.items(), key=lambda kv: cards[kv[0]]["folder"] if kv[0] in cards else ""):
        c = cards.get(cid)
        if c is None:
            continue
        n = Counter(f["place"] for f in fs)
        lib, total, status = n.get("library", 0), len(fs), c["status"]
        name = c["name"] or os.path.basename(c["folder"])
        base = {"kind": "card", "card": cid, "card_status": status, "name": name}
        if status == "imported" and lib < total:
            where = ", ".join(f"{v} {WORDS[k]}" for k, v in n.items() if k != "library")
            out.append({**base, "text": f"{name}: card says imported; {total - lib} of {total} files are not in the"
                        f" library ({where})"})  # fmt: skip
        elif status != "imported" and lib == total:
            out.append({**base, "text": f"{name}: card says {status}; all {total} files are in the library"})
        elif status != "imported" and lib and not (n.get("review") or n.get("source")):
            rest = ", ".join(f"{v} {WORDS[k]}" for k, v in n.items() if k != "library")
            out.append({**base, "text": f"{name}: card says {status}; {lib} of {total} files are in the library,"
                        f" none waits ({rest})"})  # fmt: skip
        elif status == "picked" and not lib:
            have = sh.by_mbid.get(c["pick"] or "")
            more = (
                f"; the picked release is already in the library (album {have}): importing it makes a double"
                if have is not None
                else ""
            )
            out.append({**base, "label": "picked, not imported", "album": have,
                        "text": f"{name}: picked {(c['pick_at'] or '')[:10]} ({c['pick_who'] or '?'}),"
                        f" not imported{more}"})  # fmt: skip
    return out


# --- storage and the task ---------------------------------------------------------------------


def rank(summary: dict) -> int:
    w = summary.get("worst") or ""
    return SEVERITY.index(w) if w in SEVERITY else len(SEVERITY)


def store(conn, result: dict) -> None:
    body = {k: result[k] for k in ("folders", "findings", "files")}
    conn.execute(
        """INSERT INTO audits (artist, summary, trail, updated) VALUES (?, ?, ?, ?)
           ON CONFLICT (artist) DO UPDATE SET summary = excluded.summary, trail = excluded.trail,
           version = audits.version + 1, updated = excluded.updated""",
        (result["artist"], json.dumps(result["summary"], ensure_ascii=False),
         json.dumps(body, ensure_ascii=False), db.now()),
    )  # fmt: skip


def step_audit(run: tasks.Run) -> dict:
    s = run.settings
    names = [run.args["artist"]] if run.args.get("artist") else artists(s)
    sh = Shared(run.conn, s)
    done = run.ctx.setdefault("audited", [])
    worst = Counter()
    for name in names:
        if name in done:
            continue
        if run.stopping():
            raise tasks.Interrupted()
        result = audit_artist(sh, name)
        store(run.conn, result)
        done.append(name)
        worst[result["summary"]["worst"] or "clean"] += 1
    return {"artists": len(names), "worst": dict(worst)}


tasks.kind(KIND, [("audit", step_audit)])
