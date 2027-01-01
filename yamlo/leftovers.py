"""After an import: what is left of the artist's folder at the music root.

A release brought in from the downloads is hard links (links.py), and the
import takes out of the folder what an album needs. What it leaves there
(text files, scans beside the albums) are second names of files the downloads
still have, and they kept the folder from going.

Task kind `leftovers` ({"artist"}), queued when an artist's import ends:

  - any audio still in the folder: nothing is touched. It was not imported,
    and what lies beside it belongs with it;
  - a file that is the very same file (device and inode) as one in the
    downloads folder goes: only this second name of it does. Each is checked
    again right before, and listed in <work dir>/<artist>/leftovers.tsv;
  - a file that is only here stays, and so does the folder it is in;
  - folders with nothing left but system clutter go, the artist's own too.

Nothing in the downloads folder is written to or removed. A second run finds
what the first one left: a folder that is gone is done."""

import csv
import os

from . import cleanup, db, links, tasks
from . import library_files as lf
from .bring import OVER, _setup, _teardown, busy, good_name, status_of
from .pipeline import work_dir

KIND = "leftovers"


def folder(settings, artist: str) -> str:
    """The artist's folder; Stopped when the name is not one of an artist."""
    path = cleanup.artist_dir(settings, artist) if settings.music_root and good_name(settings, artist) else ""
    own = [os.path.realpath(str(p)) for p in (settings.downloads_dir, settings.intake_dir, settings.library_dir,
                                              settings.work_dir, settings.inbox_dir) if p]  # fmt: skip
    if not path or artist in (".", "..") or any((p + os.sep).startswith(path + os.sep) for p in own):
        raise tasks.Stopped(f"{artist}: not an artist's folder")
    if os.path.lexists(path) and (os.path.realpath(path) != path or not os.path.isdir(path)):
        raise tasks.Stopped(f"{artist}: not a folder of its own")
    return path


def _files(top: str):
    """(path, its stat) of every file under a folder but system clutter."""
    for dp, dns, fns in os.walk(top):
        for n in fns + [d for d in dns if os.path.islink(os.path.join(dp, d))]:
            if not lf.clutter(n):
                p = os.path.join(dp, n)
                yield p, os.lstat(p)
        dns[:] = [d for d in dns if d not in lf.CLUTTER_DIRS]


def _same(a: str, b: str) -> bool:
    """Two names of one regular file, both there now."""
    try:
        x, y = os.lstat(a), os.lstat(b)
    except OSError:
        return False
    return links.inode(x) == links.inode(y) and x.st_nlink > 1 and not os.path.islink(a) and a != b


def seeded(top: str, downloads: str, mine: list[str], stopping=lambda: False) -> dict[str, str]:
    """{file of the folder: the same file in the downloads}. Most lie there
    under the same path; the rest are looked for by inode."""
    out, want = {}, {}
    for p in mine:
        twin = os.path.join(downloads, os.path.relpath(p, top))
        if _same(p, twin):
            out[p] = twin
        elif (st := os.lstat(p)).st_nlink > 1:
            want.setdefault(links.inode(st), []).append(p)
    for dp, _, fns in os.walk(downloads) if want else ():
        if stopping():
            raise tasks.Interrupted()
        for n in fns:
            q = os.path.join(dp, n)
            try:
                found = want.pop(links.inode(os.lstat(q)), ())
            except OSError:
                continue
            out.update((p, q) for p in found if _same(p, q))
        if not want:
            break
    return out


def step_leftovers(run: tasks.Run) -> dict:
    s, artist = run.settings, run.args["artist"]
    top = folder(s, artist)
    if status_of(run.conn, artist) not in OVER or busy(run.conn, artist):
        raise tasks.Stopped(f"{artist} is not imported: its folder stays")
    if not os.path.isdir(top):
        return {"files": 0, "folder": "gone"}
    if lf.has_audio(top):
        return {"files": 0, "folder": "stays", "note": "audio files are in it still: nothing touched"}
    down = os.path.realpath(str(s.downloads_dir)) if s.downloads_dir else ""
    same = seeded(top, down, [p for p, _ in _files(top)], run.stopping) if down and os.path.isdir(down) else {}
    log, n = os.path.join(work_dir(s), artist, "leftovers.tsv"), 0
    if same:
        os.makedirs(os.path.dirname(log), exist_ok=True)
        with open(log, "a", encoding="utf-8", errors="surrogateescape", newline="") as fh:
            w = csv.writer(fh, delimiter="\t")
            for p, twin in sorted(same.items()):
                if run.stopping():
                    raise tasks.Interrupted()
                if not _same(p, twin):
                    continue  # the downloads let go of it since: this is the last one
                w.writerow([db.now(), p, twin])
                fh.flush()
                os.unlink(p)
                n += 1
    for dp, _, _ in os.walk(top, topdown=False):
        lf.drop_bare(dp)
    stay = sum(1 for _ in _files(top))
    out = {"files": n, "folder": "stays" if os.path.isdir(top) else "gone"}
    if stay:
        out["note"] = f"{stay} files are only here: they stay"
    tasks.event(run.conn, "folder cleaned up", run.task["who"], run.id, artist, **out)
    return out


def setup(run: tasks.Run, first: str) -> None:
    folder(run.settings, run.args["artist"])  # before the lock: that holds the name
    run.args.setdefault("target", run.args["artist"])  # whose lock it is
    _setup(run, first)


tasks.kind(KIND, [("clean up", step_leftovers)], setup=setup, teardown=_teardown)
