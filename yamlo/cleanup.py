"""Clean-up: what can go from an artist's folder at the music root before it
is imported (or imported again).

Two things are looked for:

  same     a file that is byte for byte a file of the downloads folder. The
           torrent client seeds that one, so this one is spare.
  broken   an audio file that stopped the artist's decode (decode.tsv). It
           is held against the .torrent files there are, piece by piece:
             published  the pieces match: the release was broken when it was
                        published (or this decoder cannot read it), and the
                        same torrent would bring the same file again;
             damaged    they differ: the file went bad here, and the same
                        torrent brings a good one;
             unknown    no .torrent has it, or none of its pieces can be
                        checked alone.

Each .torrent found for the artist's files is listed with the page it came
from (its comment). Its announce address is never kept or shown: it often
holds the person's own key.

Task kind `cleanup` ({"artist"}, or none for every artist listed): reads
only; the result is kept in `cleanups`. Delete kind `clean-up`: what the
person chose of it, as a list to read and run. The files, and the copies in
the downloads folder that stay, must be as the check saw them: a file that
changed stops the run with nothing deleted. A .torrent never goes.
"""

import csv
import hashlib
import json
import os
import re
from collections import defaultdict
from urllib.parse import urlsplit

from . import db, decode, deletes, tasks
from .artists import measure, skipped
from .audio import wv_image
from .beetsplug.keepextras import _bdecode
from .text import AUDIO_EXTS, ext_of, junk_name

KIND = "cleanup"
DELETE = "clean-up"
# artist folders with something left to import
STATUSES = ("queued", "stopped", "failed", "parked")
PUBLISHED, DAMAGED, UNKNOWN = "published", "damaged", "unknown"
CHUNK = 4 << 20
TORRENT_MAX = 32 << 20
URL = re.compile(r"https?://[^\s\"'<>]+")
MOVED_HOSTS = {"torrents.ru": "rutracker.org"}  # the same site and topic numbers under its new name


def configured(settings) -> bool:
    return bool(settings.music_root and settings.work_dir)


def artist_dir(settings, artist: str) -> str:
    return os.path.join(os.path.realpath(str(settings.music_root)), artist)


def artists(conn, settings) -> list[dict]:
    """The artists with a folder that waits: name, status, broken files."""
    out = []
    for r in conn.execute("SELECT name, status, audio_files, size_bytes FROM artists ORDER BY name"):
        if r["status"].split(":")[0] not in STATUSES or skipped(r["name"], settings) or os.sep in r["name"]:
            continue
        if os.path.isdir(artist_dir(settings, r["name"])):
            n = len(stops(settings, r["name"]))
            seen = conn.execute("SELECT summary FROM cleanups WHERE artist = ?", (r["name"],)).fetchone()
            if seen:  # the check may have found some of them good
                n = min(n, json.loads(seen["summary"])["broken"])
            out.append({**{k: r[k] for k in r.keys()}, "stops": n})
    return out


def stops(settings, artist: str) -> list[tuple[str, int, str]]:
    """(path, size, error) of the files that stopped the decode and are still
    the files it read."""
    top = artist_dir(settings, artist)
    out = []
    try:
        with open(os.path.join(str(settings.work_dir), artist, "decode.tsv"), encoding="utf-8") as fh:
            rows = list(csv.reader(fh, delimiter="\t"))
    except FileNotFoundError:
        return out
    for r in rows:
        if len(r) > 4 and r[3] == "stop" and r[1].isdigit():
            path = os.path.realpath(r[0])
            if path.startswith(top + os.sep) and os.path.isfile(path) and os.path.getsize(path) == int(r[1]):
                out.append((path, int(r[1]), r[4]))
    return out


def files_of(top: str) -> dict[str, os.stat_result]:
    """Every regular file under a folder; links and hidden folders left out."""
    out = {}
    for dp, dns, fns in os.walk(top):
        dns[:] = [d for d in dns if not d.startswith((".", "@"))]
        for n in fns:
            p = os.path.join(dp, n)
            if not os.path.islink(p):
                out[p] = os.lstat(p)
    return out


def _is_audio(path: str) -> bool:
    n = os.path.basename(path)
    return ext_of(n) in AUDIO_EXTS and not n.startswith(".") and not junk_name(n)


def _mark(path: str, st: os.stat_result) -> dict:
    return {"path": path, "size": st.st_size, "mtime": st.st_mtime_ns, "ino": st.st_ino}


def _unchanged(m: dict) -> bool:
    try:
        st = os.lstat(m["path"])
    except OSError:
        return False
    return (st.st_size, st.st_mtime_ns, st.st_ino) == (m["size"], m["mtime"], m["ino"])


# --- byte for byte --------------------------------------------------------------------------


def same_bytes(a: str, b: str, stopping=lambda: False) -> bool:
    with open(a, "rb") as fa, open(b, "rb") as fb:
        while True:
            if stopping():
                raise tasks.Interrupted()
            x, y = fa.read(CHUNK), fb.read(CHUNK)
            if x != y:
                return False
            if not x:
                return True


def twins(mine: dict, kept: dict, stopping=lambda: False) -> list[dict]:
    """The files of `mine` that `kept` has too, each with the copy that stays.
    A file that is the same one under two names is no spare copy."""
    by_size = defaultdict(list)
    for p, st in kept.items():
        by_size[st.st_size].append(p)
    out = []
    for p, st in sorted(mine.items()):
        if not st.st_size or p.lower().endswith(".torrent"):
            continue
        name = os.path.basename(p)
        for q in sorted(by_size.get(st.st_size, ()), key=lambda q: os.path.basename(q) != name):
            if (st.st_ino, st.st_dev) == (kept[q].st_ino, kept[q].st_dev):
                break  # brought in as a link: it takes no space, and the import needs it
            if same_bytes(p, q, stopping):
                out.append({**_mark(p, st), "kept": _mark(q, kept[q]), "audio": _is_audio(p)})
                break
    return out


# --- against the .torrent files --------------------------------------------------------------


def _text(v) -> str:
    return v.decode("utf-8", "replace") if isinstance(v, bytes) else ""


def source_url(meta: dict) -> str:
    """The page a .torrent came from; "" when it names none."""
    for key in (b"comment", b"publisher-url", b"comment.utf-8"):
        m = URL.search(_text(meta.get(key)))
        if m:
            u = urlsplit(m.group(0))
            host = (u.hostname or "").removeprefix("www.")
            if "announce" in u.path or "passkey" in u.query:
                continue
            return u._replace(netloc=MOVED_HOSTS.get(host, u.netloc.rpartition("@")[2])).geturl()
    return ""


class Torrent:
    """A .torrent's files, and whether a file on disk has the pieces it says."""

    def __init__(self, path: str):
        with open(path, "rb") as fh:
            meta, _ = _bdecode(fh.read(TORRENT_MAX), 0)
        info = meta[b"info"]
        self.pieces, self.length = info[b"pieces"], info[b"piece length"]
        if self.length <= 0:
            raise ValueError("no piece length")
        self.name = _text(info.get(b"name.utf-8") or info.get(b"name"))
        self.url = source_url(meta)
        self.key = hashlib.sha1(self.pieces).hexdigest()
        self.files, at = [], 0  # (start, size, path parts, padding)
        for f in info.get(b"files") or [{b"path": [self.name.encode()], b"length": info.get(b"length")}]:
            parts = [_text(x) for x in (f.get(b"path.utf-8") or f[b"path"])]
            self.files.append((at, f[b"length"], parts, b"p" in f.get(b"attr", b"")))
            at += f[b"length"]
        self.total = at

    def names(self):
        for n, (_, size, parts, pad) in enumerate(self.files):
            if parts and not pad:
                yield n, (parts[-1], size)

    def _beside(self, n: int, path: str) -> dict[int, str]:
        """Where the torrent's files are, seen from the n-th at `path`: only
        that one when it does not lie as the torrent has it."""
        parts = self.files[n][2]
        out = {n: path}
        at = path.split(os.sep)
        if at[-len(parts) :] != parts or len(at) <= len(parts):
            return out
        root = os.sep.join(at[: -len(parts)])
        for i, (_, _, p, pad) in enumerate(self.files):
            if i != n and not pad and not any(x in ("", ".", "..") or "/" in x or "\0" in x for x in p):
                out[i] = os.path.join(root, *p)
        return out

    def verdict(self, n: int, path: str, stopping=lambda: False) -> str:
        start, size, _, _ = self.files[n]
        if not size:
            return UNKNOWN
        where, handles, checked = self._beside(n, path), {}, 0

        def read(i: int, at: int, count: int) -> bytes | None:
            if self.files[i][3]:
                return bytes(count)
            if i not in handles:
                try:
                    ok = i in where and os.path.getsize(where[i]) == self.files[i][1]
                    handles[i] = open(where[i], "rb") if ok else None  # noqa: SIM115 -- closed below
                except OSError:
                    handles[i] = None
            if handles[i] is None:
                return None
            handles[i].seek(at)
            return handles[i].read(count)

        first = n
        try:
            for piece in range(start // self.length, (start + size - 1) // self.length + 1):
                if stopping():
                    raise tasks.Interrupted()
                lo, hi = piece * self.length, min((piece + 1) * self.length, self.total)
                while first > 0 and self.files[first][0] > lo:
                    first -= 1
                while self.files[first][0] + self.files[first][1] <= lo:
                    first += 1
                data, i = b"", first
                while data is not None and i < len(self.files) and self.files[i][0] < hi:
                    a, b = max(lo, self.files[i][0]), min(hi, self.files[i][0] + self.files[i][1])
                    if b > a:
                        got = read(i, a - self.files[i][0], b - a)
                        data = None if got is None else data + got
                    i += 1
                if data is None:
                    continue
                if hashlib.sha1(data).digest() != self.pieces[piece * 20 : piece * 20 + 20]:
                    # a piece shared with a neighbour may differ because of the neighbour
                    if lo >= start and hi <= start + size:
                        return DAMAGED
                    continue
                checked += 1
        finally:
            for h in handles.values():
                if h:
                    h.close()
        return PUBLISHED if checked else UNKNOWN


def torrents(settings, artist: str, mine: dict) -> list[tuple[Torrent, int, int]]:
    """The .torrent files that hold any audio of the artist's folder: (torrent,
    its audio files here by name and size, its audio files)."""
    have = {(os.path.basename(p), st.st_size) for p, st in mine.items() if _is_audio(p)}
    paths = [p for p in mine if p.lower().endswith(".torrent")]
    if settings.torrents_dir and os.path.isdir(settings.torrents_dir):
        paths += [e.path for e in os.scandir(settings.torrents_dir) if e.name.endswith(".torrent")]
    out, seen = [], set()
    for p in sorted(paths):
        try:
            t = Torrent(p)
        except Exception:  # noqa: BLE001,S112 -- not a .torrent with v1 pieces: it tells nothing
            continue
        if t.key in seen:
            continue
        seen.add(t.key)
        audio = [k for _, k in t.names() if _is_audio(k[0])]
        here = sum(k in have for k in audio)
        if here:
            out.append((t, here, len(audio)))
    return out


def judge(path: str, size: int, found: list[Torrent], stopping=lambda: False) -> tuple[str, list[str]]:
    """The verdict on a broken file, and the torrents that say so (their keys)."""
    says = defaultdict(list)
    for t in found:
        for n, k in t.names():
            if k == (os.path.basename(path), size):
                says[t.verdict(n, path, stopping)].append(t.key)
    for v in (PUBLISHED, DAMAGED, UNKNOWN):
        if says[v]:
            return v, says[v]
    return UNKNOWN, []


# --- the check ----------------------------------------------------------------------------------


def look(settings, artist: str, stopping=lambda: False) -> dict:
    top = artist_dir(settings, artist)
    mine = files_of(top)
    downloads = os.path.realpath(str(settings.downloads_dir)) if settings.downloads_dir else ""
    same = twins(mine, files_of(downloads), stopping) if downloads and os.path.isdir(downloads) else []
    kept = {s["path"]: s["kept"]["path"] for s in same}
    # a WavPack behind a disc image stopped the decode before yamlo could read
    # one: tested again, so a good file is never offered as broken
    bad = [b for b in stops(settings, artist) if b[0] in mine and not (wv_image(b[0]) and decode.check(b[0]).ok)]
    found = torrents(settings, artist, mine)
    folders = defaultdict(list)
    for path, size, error in bad:
        verdict, keys = judge(path, size, [t for t, _, _ in found], stopping)
        folders[os.path.dirname(path)].append(
            {**_mark(path, mine[path]), "error": error, "verdict": verdict, "torrents": keys,
             "kept": kept.get(path, "")})  # fmt: skip
    broken = []
    for d, fs in sorted(folders.items()):
        audio = [p for p in mine if p.startswith(d + os.sep) and _is_audio(p)]
        broken.append({"folder": os.path.relpath(d, top), "files": fs, "audio": len(audio)})
    return {"same": same, "broken": broken,
            "torrents": [{"key": t.key, "name": t.name, "url": t.url, "here": h, "audio": n}
                         for t, h, n in sorted(found, key=lambda x: (-x[1], x[0].name))]}  # fmt: skip


def summary(result: dict) -> dict:
    said = [f["verdict"] for b in result["broken"] for f in b["files"]]
    return {
        "same": len(result["same"]),
        "same_audio": sum(s["audio"] for s in result["same"]),
        "same_bytes": sum(s["size"] for s in result["same"]),
        "broken": len(said),
        "torrents": len(result["torrents"]),
        **{v: said.count(v) for v in (PUBLISHED, DAMAGED, UNKNOWN)},
    }


def step_check(run: tasks.Run) -> dict:
    s = run.settings
    if not configured(s):
        raise tasks.Stopped("no music root or no work dir")
    waiting = [a["name"] for a in artists(run.conn, s)]
    names = [run.args["artist"]] if run.args.get("artist") else waiting
    if run.args.get("artist") and run.args["artist"] not in waiting:
        return {"artists": 0, "note": f"{run.args['artist']}: no folder that waits"}
    rows = run.conn.execute("SELECT artist, summary FROM cleanups WHERE task_id = ?", (run.id,))
    done = {r["artist"]: json.loads(r["summary"]) for r in rows}
    for name in names:
        if name in done:  # this task checked it before the worker restarted
            continue
        result = look(s, name, run.stopping)
        done[name] = summary(result)
        run.conn.execute(
            """INSERT INTO cleanups (artist, summary, result, task_id, updated)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT (artist) DO UPDATE SET summary = excluded.summary, result = excluded.result,
               choice = '{}', task_id = excluded.task_id, updated = excluded.updated""",
            (name, json.dumps(done[name]), json.dumps(result, ensure_ascii=False), run.id, db.now()),
        )
    return {"artists": len(names), "same": sum(d["same"] for d in done.values()),
            "broken": sum(d["broken"] for d in done.values())}  # fmt: skip


tasks.kind(KIND, [("check", step_check)])


# --- the delete ------------------------------------------------------------------------------------


def choose(conn, artist: str, same: bool, broken: dict[str, str]) -> None:
    """Keep what the person chose, for the plan: the spare copies or not, and
    per folder with broken files "files" (those files) or "folder" (all of it)."""
    row = conn.execute("SELECT result FROM cleanups WHERE artist = ?", (artist,)).fetchone()
    if row is None:
        raise ValueError(f"{artist} has not been checked")
    known = {b["folder"] for b in json.loads(row["result"])["broken"]}
    for folder, what in broken.items():
        if folder not in known:
            raise ValueError(f"no broken files in {folder}")
        if what not in ("files", "folder"):
            raise ValueError(f"{folder}: files or folder, not {what}")
        if what == "folder" and folder == ".":
            raise ValueError("the artist's own folder never goes as a whole")
    if not same and not broken:
        raise ValueError("nothing chosen")
    choice = json.dumps({"same": same, "broken": broken}, ensure_ascii=False)
    conn.execute("UPDATE cleanups SET choice = ? WHERE artist = ?", (choice, artist))


def plan_clean(conn, settings, artist: str) -> dict:
    row = conn.execute("SELECT * FROM cleanups WHERE artist = ?", (artist,)).fetchone()
    choice = json.loads(row["choice"]) if row else {}
    if not choice:
        raise tasks.Stopped(f"{artist}: nothing chosen on the Clean-up page")
    result, top = json.loads(row["result"]), artist_dir(settings, artist)
    files, checks, stay = {}, [], []
    if choice["same"]:
        for s in result["same"]:
            files[s["path"]] = {k: s[k] for k in ("path", "size", "mtime", "ino")} | {"kept": s["kept"]}
            stay.append(s["path"])
        checks.append(f"{len(stay)} files are byte for byte in the downloads folder: that copy is then the only one")
    n_broken = n_whole = n_play = 0
    for b in result["broken"]:
        what = choice["broken"].get(b["folder"])
        if not what:
            continue
        bad = {f["path"] for f in b["files"]}
        for f in b["files"]:
            files.setdefault(f["path"], {k: f[k] for k in ("path", "size", "mtime", "ino")})
        n_broken += len(bad)
        if what == "folder" and b["folder"] != ".":
            n_whole += 1
            for p, st in files_of(os.path.join(top, b["folder"])).items():
                if not p.lower().endswith(".torrent"):
                    n_play += _is_audio(p) and p not in bad and p not in files
                    files.setdefault(p, _mark(p, st))
    if n_broken:
        checks.append(f"{n_broken} audio files that do not decode")
    if n_whole:
        checks.append(f"whole folders: {n_whole}, with {n_play} more audio files that may play")
    changed = [f["path"] for f in files.values() if not _unchanged(f) or ("kept" in f and not _unchanged(f["kept"]))]
    if changed:
        raise tasks.Stopped(f"{len(changed)} files changed since the check, check {artist} again: {changed[0]}")
    dirs = set()
    for p in files:
        d = os.path.dirname(p)
        while d.startswith(top + os.sep):
            dirs.add(d)
            d = os.path.dirname(d)
    gb = sum(f["size"] for f in files.values()) / 1e9
    return {"files": [files[p] for p in sorted(files)], "dirs": sorted(dirs), "artist": artist, "checks": checks,
            "summary": f"{artist}: {len(files)} files, {gb:.2f} GB of spare copies and broken files"}  # fmt: skip


def run_clean(conn, settings, row, plan: dict) -> dict:
    changed = [f["path"] for f in plan["files"] if not _unchanged(f)]
    gone = [f["kept"]["path"] for f in plan["files"] if "kept" in f and not _unchanged(f["kept"])]
    if changed or gone:
        what = f"the copy that would stay changed or is gone: {gone[0]}" if gone else f"changed: {changed[0]}"
        raise tasks.Stopped(f"{len(changed) + len(gone)} files are not as the check saw them, nothing deleted; {what}")
    return deletes.remove_listed(plan)


def after_clean(conn, settings, row, plan: dict, result: dict) -> None:
    n, size = measure(artist_dir(settings, plan["artist"]))
    conn.execute("UPDATE artists SET audio_files = ?, size_bytes = ?, updated = ? WHERE name = ?",
                 (n, size, db.now(), plan["artist"]))  # fmt: skip
    tasks.enqueue(conn, KIND, {"artist": plan["artist"]}, who=f"delete:{row['id']}")


deletes.kind(DELETE, plan_clean, run=run_clean, after=after_clean)
