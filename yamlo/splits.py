"""Split albums: one folder a music server shows as several albums.

`report` reads beets' database (read-only) and, optionally, the move logs:
  albumartist  albums with no album artist, items of an album without one,
               or more than one album artist across an album's items (the
               server groups an album by album artist: as-is imports that
               wrote only `artist` split one folder per track artist)
  folders      folders holding items of more than one beets album
  parked       (from <work dir>/*/beets/moves.tsv) source folders whose files
               went to more than one album folder, each file counted at its
               latest destination
Task kind `split-albums` makes the report in the worker (its step result);
`GET /api/v1/split-albums` makes it on request.

The fix for an album artist: task kind `set-albumartist`, arguments
{"album": beets' album id, "value": the album artist}. It holds the work
dir's lock, and:
  1. checks every file of the album first: there, and not hard-linked;
     nothing is changed when one is not;
  2. `beet modify -a -y -M -W id:<album> albumartist=<value>` (and comp=1 for
     "Various Artists"): beets' database only. -W writes no file, because
     beets' own write is not guarded; -M moves none, so the files stay in
     their folder (the path format would put them under the new album
     artist; `beet move` does that, if wanted);
  3. writes the album artist into each file through the guarded write
     (`write.guarded`: no hard link, the audio hash unchanged, the file's
     mtime now, so the music server's scan sees the edit); a file that says
     so already is left alone;
  4. reads both back: beets and every file say the value.
A write refused after step 2 stops the task, with the files written listed;
running it again writes the rest.
"""

import csv
import glob
import os
from collections import Counter, defaultdict

from . import library, tasks
from . import library_files as lf
from .pipeline import work_dir
from .rematch import read_album
from .rematch import release_lock as teardown
from .rematch import setup as beets_setup
from .write import WriteRefused, guarded

VARIOUS = "Various Artists"


def suggest(album_level: str, item_albumartists: Counter, artists: Counter) -> str:
    """The album artist to offer: the album's own, the one its items share,
    the one artist of every track, else Various Artists."""
    if album_level:
        return album_level
    named = [k for k in item_albumartists if k]
    if len(named) == 1:
        return named[0]
    named = [k for k in artists if k]
    return named[0] if len(named) == 1 else VARIOUS


def parked_splits(work: str) -> list[dict]:
    """Source folders whose files went to more than one album folder, from
    every artist's move log."""
    out = []
    for log in sorted(glob.glob(os.path.join(work, "*", "beets", "moves.tsv"))):
        by_src: dict[str, set[str]] = defaultdict(set)
        for src, dst in lf.read_moves(log).items():
            by_src[os.path.dirname(src)].add(os.path.dirname(dst))
        for src, dests in sorted(by_src.items()):
            if len(dests) > 1:
                out.append({"folder": src, "albums": sorted(dests), "log": os.path.relpath(log, work)})
    return out


def report(lib_path, work: str | None = None, base: str = "") -> dict:
    """The report; `base`: beets' music directory (its paths are relative to it)."""
    conn = library.connect_ro(lib_path)
    try:
        acols, icols = library.columns(conn, "albums"), library.columns(conn, "items")
        afields = [c for c in ("id", "album", "albumartist", "mb_albumid") if c in acols]
        albums = {r["id"]: dict(r) for r in conn.execute(f"SELECT {', '.join(afields)} FROM albums")}
        ifields = [c for c in ("id", "album_id", "path", "albumartist", "artist") if c in icols]
        items = [dict(r) for r in conn.execute(f"SELECT {', '.join(ifields)} FROM items WHERE album_id IS NOT NULL")]
    finally:
        conn.close()
    by_album: dict[int, list[dict]] = defaultdict(list)
    by_folder: dict[str, Counter] = defaultdict(Counter)
    for i in items:
        i["path"] = library.path_of(i["path"], base)
        by_album[i["album_id"]].append(i)
        by_folder[os.path.dirname(i["path"])][i["album_id"]] += 1
    artist_rows = []
    for aid, its in sorted(by_album.items()):
        a = albums.get(aid, {})
        album_level = (a.get("albumartist") or "").strip()
        item_aa = Counter((i.get("albumartist") or "").strip() for i in its) if "albumartist" in icols else Counter()
        artists = Counter((i.get("artist") or "").strip() for i in its)
        why = []
        if not album_level:
            why.append("the album has no album artist")
        if item_aa.get(""):
            why.append(f"{item_aa['']} of {len(its)} items have no album artist")
        if len([k for k in item_aa if k]) > 1:
            why.append(f"{len([k for k in item_aa if k])} album artists across the items")
        if why:
            artist_rows.append({"album": aid, "title": a.get("album"), "albumartist": album_level,
                                "item_albumartists": dict(item_aa), "artists": dict(artists), "tracks": len(its),
                                "folder": library.folder_of([i["path"] for i in its]), "why": why,
                                "suggestion": suggest(album_level, item_aa, artists)})  # fmt: skip
    folder_rows = []
    for folder, ids in sorted(by_folder.items()):
        if len(ids) > 1:
            folder_rows.append({"folder": folder, "albums": [
                {"id": aid, "title": albums.get(aid, {}).get("album"), "albumartist": albums.get(aid, {}).get(
                    "albumartist"), "mb_albumid": albums.get(aid, {}).get("mb_albumid"), "tracks": n}
                for aid, n in sorted(ids.items())]})  # fmt: skip
    out = {"albumartist": artist_rows, "folders": folder_rows}
    if work is not None:
        out["parked"] = parked_splits(work)
    out["counts"] = {k: len(v) for k, v in out.items()}
    return out


# --- the report as a task ---------------------------------------------------------------------


def step_report(run: tasks.Run) -> dict:
    path = library.db_path(run.settings)
    if path is None or not path.is_file():
        raise tasks.Stopped("no beets library")
    work = work_dir(run.settings) if (run.settings.work_dir or run.settings.music_root) else None
    out = report(path, work if run.args.get("moves", True) else None, str(run.settings.library_dir or ""))
    tasks.event(run.conn, "split albums", run.task["who"], run.id, **out["counts"])
    return out


tasks.kind("split-albums", [("report", step_report)])


# --- the fix: one album artist on every item ------------------------------------------------------


def _set(value: str, comp: bool):
    def change(path: str) -> None:
        from mediafile import MediaFile

        m = MediaFile(path)
        m.albumartist = value
        if comp:
            m.comp = True
        m.save()

    return change


def _says(path: str, value: str, comp: bool = False) -> bool:
    from mediafile import MediaFile

    try:
        m = MediaFile(path)
        return (m.albumartist or "") == value and (not comp or bool(m.comp))
    except Exception:  # noqa: BLE001 -- unreadable: not saying it
        return False


def step_set(run: tasks.Run) -> dict:
    beets = run.ctx["beets"]
    aid, value = int(run.args["album"]), str(run.args.get("value") or "").strip()
    if not value:
        raise tasks.Stopped("no album artist given")
    a = read_album(beets, aid)
    if a is None or not a["items"]:
        raise tasks.Stopped(f"beets has no album {aid} with items")
    paths = [i["path"] for i in a["items"]]
    missing = [p for p in paths if not os.path.isfile(p)]
    if missing:
        raise tasks.Stopped(f"{len(missing)} files are not there, e.g. {missing[0]}; nothing changed")
    linked = [p for p in paths if os.stat(p).st_nlink > 1]
    if linked:
        raise tasks.Stopped(f"hard-linked: {linked[0]}; nothing changed")
    comp = value == VARIOUS
    r = beets.run(
        ["modify", "-a", "-y", "-M", "-W", f"id:{aid}", f"albumartist={value}", *(["comp=1"] if comp else [])]
    )
    if r.returncode != 0:
        raise tasks.Stopped(f"beet modify exited {r.returncode}; nothing changed")
    written, already, refused = [], 0, []
    log = os.path.join(work_dir(run.settings), "albumartist", "tag-writes.tsv")

    def logit(ev: dict) -> None:
        os.makedirs(os.path.dirname(log), exist_ok=True)
        with open(log, "a", encoding="utf-8", newline="") as fh:
            csv.writer(fh, delimiter="\t").writerow([ev["time"], run.id, ev["path"], ev["hash"]])

    for p in paths:
        if _says(p, value, comp):
            already += 1
            continue
        try:
            guarded(p, _set(value, comp), logit)
            written.append(p)
        except WriteRefused as e:
            refused.append(f"{os.path.basename(p)}: {e}")
    now = read_album(beets, aid) or {"items": []}
    db_off = [i["path"] for i in now["items"] if (i.get("albumartist") or "") != value]
    if (now.get("albumartist") or "") != value:
        db_off.insert(0, f"album {aid}")
    files_off = [p for p in paths if not _says(p, value, comp)]
    out = {
        "album": aid,
        "value": value,
        "tracks": len(paths),
        "written": len(written),
        "already": already,
        "refused": refused,
        "beets_differs": db_off[:10],
        "files_differ": [os.path.basename(p) for p in files_off],
    }
    tasks.event(run.conn, "album artist set", run.task["who"], run.id, **out)
    if refused or db_off or files_off:
        raise tasks.Stopped(f"album artist of album {aid}: {len(written)} files written; refused {refused[:5]};"
                            f" beets differs {db_off[:3]}; files differ {out['files_differ'][:3]}")  # fmt: skip
    return out


tasks.kind("set-albumartist", [("write", step_set)], setup=beets_setup, teardown=teardown)


def queue_set(conn, album_id: int, value: str, who: str = "", **opts) -> int:
    return tasks.enqueue(conn, "set-albumartist", {"album": int(album_id), "value": value, **opts}, who=who)
