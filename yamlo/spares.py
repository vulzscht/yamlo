"""Spare copies: a lossy file or an ALAC beside a FLAC of the same track.

Only the FLAC is imported. What happens to the other copy depends on where it
comes from:
- from a torrent (it lies in the downloads, is a link to a file there, or a
  saved .torrent names a file of its name and size), or when that cannot be
  told: it is marked, in the table `skips`, and left as it is. A link in the
  artist's folder goes, the seeded file stays; a file that is only here moves
  out of the import's way, into <work dir>/<artist>/skipped/. No later import
  takes it, until a person unmarks it (the Skipped page).
- otherwise it is removed, and listed with the FLAC that replaces it.

The same track: the same folder, or folders that differ in the format they
name only ("Album [FLAC]", "Album [MP3]"); lengths within two seconds; the same
title, or, where one has no title tag, the same name; and no track numbers that
say otherwise. A number alone proves nothing. A disc in one FLAC file counts with
the tracks of its cue. An ALAC in a folder with FLACs goes whatever track it
is (twins.py). The FLAC has to decode: beside a damaged one the copy stays.
"""

import csv
import os
import re
from collections import defaultdict
from datetime import UTC, datetime

import mutagen

from . import cleanup, db, links, tasks
from .audio import flac_sound
from .decode import codec_of
from .text import AUDIO_EXTS, LOSSLESS_CODECS, SKIP_DIRS, ext_of, junk_name, read_tags
from .twins import remove_alac_twins
from .wholes.parts import Release, natural, read

MARKED, REMOVED, KEPT = "marked", "removed", "kept"
UNSKIP = "unskip"
NEAR = 2.0  # seconds: an encoder's padding
FORMAT = re.compile(
    r"(?<![a-z])(flac|alac|m4a|aac|mp3|ogg|opus|wma|mpc|lossless|lossy|cbr|vbr|v0|v2|\d{3} ?k(b(ps|it/s)?)?|"
    r"320|256|192|128|24 ?-?bit|16 ?-?bit)(?![a-z0-9])",
    re.I,
)


def _norm(s) -> str:
    return re.sub(r"[\W_]+", "", str(s or "").casefold())


def group_of(folder: str) -> str:
    """The folder with the format its name gives left out."""
    base = FORMAT.sub(" ", os.path.basename(folder))
    return os.path.join(os.path.dirname(folder), _norm(base))


NUMBERED = re.compile(r"^\s*(?:(\d)[-.](?=\d{2}))?(\d{1,3})(?=[\s._)-]|$)[\s._)-]*")


def _named(stem: str) -> tuple[int | None, int | None, str]:
    """(disc, track, the rest) of a file name such as "1-07 Omega"."""
    m = NUMBERED.match(stem)
    return (int(m[1]) if m[1] else None, int(m[2]), stem[m.end() :]) if m else (None, None, stem)


def _number(v) -> int | None:
    m = re.match(r"\d+", str(v or ""))
    return int(m.group(0)) if m else None


def _track(path: str) -> dict | None:
    try:
        f = mutagen.File(path)
        codec = codec_of(f)
        _, tags, _, _ = read_tags(f)
        length = float(f.info.length)
    except Exception:  # noqa: BLE001 -- the decode says what is wrong with it
        return None
    stem = os.path.splitext(os.path.basename(path))[0]
    disc, n, name = _named(stem)
    title = _norm(tags.get("title"))
    return {"path": path, "codec": codec, "length": length, "title": title, "name": title or _norm(name),
            "stem": _norm(stem), "n": _number(tags.get("track")) or n,
            "disc": _number(tags.get("disc")) or disc}  # fmt: skip


def _same(a: dict, b: dict) -> bool:
    if abs(a["length"] - b["length"]) > NEAR:
        return False
    if any(a[k] and b[k] and a[k] != b[k] for k in ("n", "disc")):
        return False
    if a["title"] and b["title"]:
        return a["title"] == b["title"]
    return bool(a["name"] and a["name"] == b["name"]) or bool(a["stem"] and a["stem"] == b["stem"])


def _of_image(rel: Release) -> list[dict]:
    out = []
    for d, p in enumerate(rel.images, 1):
        if ext_of(p.files[0]) == "flac" and p.starts:
            out += [{"path": p.paths[0], "codec": "flac", "length": s, "title": _norm(t),
                     "name": _norm(t), "stem": "", "n": n,
                     "disc": d if len(rel.images) > 1 else None}
                    for n, (s, t) in enumerate(zip(p.seconds, p.titles, strict=True), 1)]  # fmt: skip
    return out


def find(top: str, broken: set[str] = frozenset()) -> list[tuple[str, str]]:
    """[(lossy file, the sound FLAC of the same track)] under a folder.
    `broken`: files the decode complained about."""
    groups: dict[str, list[str]] = defaultdict(list)
    for dp, dns, fns in os.walk(top):
        dns[:] = sorted((d for d in dns if d not in SKIP_DIRS and not d.startswith((".", "@"))), key=natural)
        names = [n for n in sorted(fns) if ext_of(n) in AUDIO_EXTS and not junk_name(n) and not n.startswith(".")]
        if names:
            groups[group_of(dp) if dp != top else dp] += [os.path.join(dp, n) for n in names]
    out = []
    for paths in groups.values():
        exts = {ext_of(p) for p in paths}
        if "flac" not in exts or len(exts) < 2:
            continue
        tracks = [t for t in map(_track, paths) if t]
        lossy = [t for t in tracks if t["codec"] and t["codec"] not in LOSSLESS_CODECS]
        if not lossy:
            continue
        flacs = [t for t in tracks if t["codec"] == "flac"]
        for d in sorted({os.path.dirname(t["path"]) for t in flacs}):
            rel = read(d)
            flacs += _of_image(rel) if rel else []
        sound: dict[str, bool] = {}
        for t in lossy:
            for f in flacs:
                if _same(t, f):
                    p = f["path"]
                    if p not in sound:
                        sound[p] = p not in broken or flac_sound(p)
                    if sound[p]:
                        out.append((t["path"], p))
                        break
    return sorted(out)


# --- where a copy comes from ---------------------------------------------------------------------


class Source:
    """Tells a file that a torrent client may seed from one that is only here."""

    def __init__(self, settings, top: str):
        self.s, self.top = settings, top
        self._links: dict | None = None
        self._named: set | None = None
        self.unsure = False

    def _downloads(self) -> str:
        d = self.s.downloads_dir
        return os.path.realpath(str(d)) if d and os.path.isdir(d) else ""

    def in_downloads(self, path: str) -> str:
        """The name the file has in the downloads; "" when it has none."""
        down, st = self._downloads(), os.stat(path)
        if not down:
            return ""
        if os.path.realpath(path).startswith(down + os.sep):
            return path
        if st.st_nlink < 2:
            return ""
        if self._links is None:
            self._links = {}
            for dp, dns, fns in os.walk(down):
                dns[:] = [d for d in dns if d not in SKIP_DIRS]
                for n in fns:
                    p = os.path.join(dp, n)
                    x = os.lstat(p)
                    if x.st_nlink > 1:
                        self._links.setdefault(links.inode(x), p)
        return self._links.get(links.inode(st), "")

    def seeded(self, path: str) -> str:
        """Why the file must stay as it is; "" when nothing speaks for it."""
        if self.in_downloads(path):
            return "from the downloads"
        st = os.stat(path)
        if st.st_nlink > 1:
            return "it has another name somewhere"
        if self._named is None:
            self._named = set()
            stores = [str(d) for d in (self.s.torrents_dir,) if d]
            # a folder that is set but not there (a mount that is gone) says nothing about any file
            self.unsure = any(d and not os.path.isdir(d) for d in (self.s.torrents_dir, self.s.downloads_dir))
            for root in [self.top, *stores]:
                for dp, _, fns in os.walk(root):
                    for n in fns:
                        if not n.lower().endswith(".torrent"):
                            continue
                        try:
                            t = cleanup.Torrent(os.path.join(dp, n))
                            self._named |= {k for _, k in t.names()}
                        except Exception:  # noqa: BLE001 -- one this cannot read: it may name anything here
                            self.unsure = True
        if (os.path.basename(path), st.st_size) in self._named:
            return "a saved torrent names it"
        return "not every torrent could be read" if self.unsure else ""


# --- what is done with one ---------------------------------------------------------------------------


def record(conn, path: str, artist: str, state: str, better: str = "", why: str = "", size: int = 0, was: str = "",
           who: str = "") -> None:  # fmt: skip
    conn.execute(
        """INSERT INTO skips (path, artist, state, better, why, size, was, who, updated)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT (path) DO UPDATE SET artist = excluded.artist, state = excluded.state, better = excluded.better,
               why = excluded.why, size = excluded.size, was = excluded.was, who = excluded.who,
               updated = excluded.updated""",
        (path, artist, state, better, why, size, was, who, db.now()),
    )


def state_of(conn, path: str) -> str:
    r = conn.execute("SELECT state FROM skips WHERE path = ?", (path,)).fetchone()
    return r["state"] if r else ""


def marked(conn) -> set[str]:
    return {r["path"] for r in conn.execute("SELECT path FROM skips WHERE state = ?", (MARKED,))}


class Sweep:
    """The spare copies of one artist's folder, or of one folder of it.
    `out`: the artist's folder in the work dir."""

    def __init__(self, conn, settings, artist: str, top: str, out: str, apply: bool = True, who: str = "import"):
        self.conn, self.s, self.artist, self.top, self.out = conn, settings, artist, top, out
        self.apply, self.who = apply, who
        self.log = os.path.join(out, "alac-twins.tsv")
        self.source = Source(settings, top)
        self.marked: list[str] = []
        self.removed: list[str] = []
        self.kept: list[str] = []

    def drop(self, path: str, better: str, why: str) -> str:
        """One copy marked or removed; the word for it in the log ("" when a
        person said that it stays)."""
        here = self.source.in_downloads(path)
        if self.conn is not None and KEPT in (state_of(self.conn, here or path), state_of(self.conn, path)):
            self.kept.append(path)
            return ""
        size, seeded = os.path.getsize(path), self.source.seeded(path)
        if not seeded:
            if self.apply:
                record(self.conn, path, self.artist, REMOVED, better, why, size, who=self.who)
                os.remove(path)
            self.removed.append(path)
            return "deleted" if self.apply else "would delete"
        if self.apply:
            if here:
                record(self.conn, here, self.artist, MARKED, better, f"{why}; {seeded}", size, who=self.who)
                if path != here and os.path.samefile(path, here):
                    os.unlink(path)  # this name only: the seeded file stays
            else:
                root = str(self.s.music_root)
                rel = os.path.relpath(path, root) if path.startswith(root + os.sep) else os.path.basename(path)
                dst = os.path.join(self.out, "skipped", rel)
                if os.path.exists(dst):
                    self.kept.append(path)
                    return ""
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                record(self.conn, dst, self.artist, MARKED, better, f"{why}; {seeded}", size, path, self.who)
                os.rename(path, dst)
        self.marked.append(path)
        return "marked" if self.apply else "would mark"

    def lossy(self, broken: set[str] = frozenset()) -> None:
        for path, better in find(self.top, broken):
            word = self.drop(path, better, f"{ext_of(path).upper()} beside a FLAC of the same track")
            if word:
                with open(self.log, "a", encoding="utf-8", newline="") as fh:
                    csv.writer(fh, delimiter="\t").writerow(
                        [datetime.now(UTC).isoformat(timespec="seconds"), word, path, f"replaced by {better}", ""]
                    )

    def alac(self, folder: str | None = None, tree: bool = False) -> None:
        def drop(path: str, why: str) -> str:
            d = os.path.dirname(path)
            stem = os.path.splitext(os.path.basename(path))[0]
            twin = os.path.join(d, stem + ".flac")
            return self.drop(path, twin if os.path.exists(twin) else d, f"ALAC: {why}")

        remove_alac_twins(folder or self.top, self.log, tree=tree, apply=self.apply, drop=drop)

    def said(self) -> str:
        would = "" if self.apply else "would be "
        out = []
        if self.marked:
            out.append(f"{len(self.marked)} spare copies {would}marked to be skipped")
        if self.removed:
            out.append(f"{len(self.removed)} spare copies {would}removed")
        return ", ".join(out)


# --- a person's word ------------------------------------------------------------------------------------


def step_unskip(run: tasks.Run) -> dict:
    """The file counts again: one that was moved aside goes back where it lay."""
    path = str(run.args["path"])
    r = run.conn.execute("SELECT * FROM skips WHERE path = ?", (path,)).fetchone()
    if r is None or r["state"] != MARKED:
        raise tasks.Stopped("not marked")
    back = r["was"]
    if back:
        if not os.path.isfile(path):
            raise tasks.Stopped(f"not there any more: {path}")
        if os.path.exists(back):
            raise tasks.Stopped(f"another file is there now: {back}")
        os.makedirs(os.path.dirname(back), exist_ok=True)
        os.rename(path, back)
        run.conn.execute("DELETE FROM skips WHERE path = ?", (path,))
    record(run.conn, back or path, r["artist"], KEPT, r["better"], r["why"], r["size"], who=run.task["who"])
    tasks.event(run.conn, "unmarked", run.task["who"], run.id, path=back or path)
    return {"path": back or path}


tasks.kind(UNSKIP, [("unskip", step_unskip)])


def rows(conn, artist: str | None = None) -> list[dict]:
    """What the Skipped page lists: marked and removed, the latest first."""
    sql = "SELECT * FROM skips WHERE state IN (?, ?) AND (? IS NULL OR artist = ?) ORDER BY artist, updated DESC, path"
    return [dict(r) for r in conn.execute(sql, (MARKED, REMOVED, artist, artist))]
