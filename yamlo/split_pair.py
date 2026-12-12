"""Split albums, the fix for a folder holding two beets albums: one album's
files into a folder of its own, and, when the two are one album twice, the
pair on Doubles.

A folder with two albums is either two releases that belong apart (a
single's CD1 and CD2, two editions) or one album twice (an ALAC copy beside
the FLAC, a reissue with bonus tracks). Either way the two need folders of
their own first: a music server shows the folder as one album, a re-match
refuses a folder with another album's audio in it, and the doubles
quarantine moves whole folders.

Task kind `split-pair`, arguments {"folder", "albums": [two or more album
ids], "move": the album to move, or null, "name": its new folder's name, or
"", "double": bool}. It holds the work dir's lock. Steps:

  move    the album's audio files into <parent>/<name>, a folder beside the
          old one (a rename: one filesystem), beets' item paths updated, each
          move appended to <work dir>/splits/moves.tsv (the Navidrome page
          reads it, so the old paths show as moved, not missing). The other
          files (rip/, artwork/, the cover) stay with the album left in the
          folder. `move` null: the copy Doubles would not keep
          (`doubles.keeper`: FLAC over ALAC, the better quality, the older
          album). `name` "": the folder's name and " [<what tells the two
          apart>]" (`disambiguation`). Refused, with nothing moved: an album
          with a file outside the folder, missing or hard-linked; a name
          with a path separator; a target folder with files in it. Run
          again, it moves what is left.
  double  (double=true) a Doubles row, source `split`, keyed
          "split:<id>+<id>": the copies judged as the plan judges a
          release's copies (identical, upgrade, different, hold). A person
          decides on /doubles; the copy that goes is quarantined from there.
Then a Navidrome scan is requested.
"""

import os

from . import compare, db, doubles, navidrome, picks, tasks
from .pipeline import work_dir
from .rematch import release_lock as teardown
from .rematch import setup as lock_setup
from .review import Refused

KIND = "split-pair"
# beets' album fields, in the order that best tells two releases of one title apart
TELLS = ("albumdisambig", "catalognum", "label", "year", "country", "albumtype", "media", "releasegroupdisambig")


def _value(a, field: str) -> str:
    try:
        v = a.get(field)
    except Exception:  # noqa: BLE001 -- a field this beets does not have
        v = None
    if field == "media" and not v:
        v = next((i.get("media") for i in a.items() if i.get("media")), "")
    return str(v or "").strip() if v not in (0, "0") else ""


def disambiguation(a, others: list) -> str:
    """The first field whose value differs from every other album's, else
    the track count, else the album id."""
    for f in TELLS:
        v = _value(a, f)
        if v and all(_value(o, f) != v for o in others):
            return v
    n = len(list(a.items()))
    if all(len(list(o.items())) != n for o in others):
        return f"{n} tracks"
    return f"album {a.id}"


def plan(settings, folder: str, album_ids: list[int], move: int | None = None, name: str = "") -> dict:
    """Which album moves, from where to where, its files: what the task will
    do. Refused when it cannot."""
    ids = [int(x) for x in album_ids]
    if len(set(ids)) < 2:
        raise Refused("bad-pair", "two or more albums of one folder", 422)
    lib = doubles.open_library(settings)
    albums = [lib.get_album(i) for i in ids]
    gone = [i for i, a in zip(ids, albums, strict=True) if a is None]
    if gone:
        raise Refused("no-such-album", f"beets has no album {gone[0]}", 404)
    folder = os.path.normpath(folder)
    ds = {a.id: doubles.describe(a) for a in albums}
    if not any(os.path.dirname(p) == folder for d in ds.values() for p in d["paths"]):
        raise Refused("not-split", f"none of the albums has a file in {folder}", 409)
    if move is None:  # the copy Doubles would not keep; of three or more, the newest of those
        kept = doubles.keeper([ds[i] for i in ids])["album_id"]
        move = max(i for i in ids if i != kept)
    move = int(move)
    if move not in ds:
        raise Refused("bad-pair", f"album {move} is not one of {ids}", 422)
    a = albums[ids.index(move)]
    tell = disambiguation(a, [o for o in albums if o is not a])
    name = (name or "").strip() or f"{os.path.basename(folder)} [{tell}]"
    if os.sep in name or name in (".", "..") or name.startswith("."):
        raise Refused("bad-name", "a folder name, without a path separator", 422)
    library_dir = str(settings.library_dir or "")
    target = os.path.join(os.path.dirname(folder), name)
    if not library_dir or not picks.under(target, library_dir) or not picks.under(folder, library_dir):
        raise Refused("not-in-library", f"{folder} is not inside the library folder", 409)
    paths = ds[move]["paths"]
    outside = [p for p in paths if os.path.dirname(p) not in (folder, target)]
    if outside:
        raise Refused("not-split", f"album {move} has files outside {folder}, e.g. {outside[0]}", 409)
    todo = [p for p in paths if os.path.dirname(p) == folder]
    missing = [p for p in todo if not os.path.isfile(p)]
    if missing:
        raise Refused("file-missing", f"{len(missing)} files of album {move} are not there, e.g. {missing[0]}", 409)
    linked = [p for p in todo if os.stat(p).st_nlink > 1]
    if linked:
        raise Refused("hard-linked", f"hard-linked (still seeding?): {linked[0]}", 409)
    if os.path.isdir(target) and todo and any(
        os.path.join(target, f) not in paths for f in os.listdir(target)
    ):  # fmt: skip
        raise Refused("target-taken", f"{target} exists and holds other files", 409)
    taken = [p for p in todo if os.path.exists(os.path.join(target, os.path.basename(p)))]
    if taken:
        raise Refused("target-taken", f"{os.path.join(target, os.path.basename(taken[0]))} exists", 409)
    return {"folder": folder, "albums": ids, "move": move, "album": f"{ds[move]['albumartist']} - {ds[move]['album']}",
            "formats": ds[move]["formats"], "tracks": ds[move]["tracks"], "name": name, "to": target,
            "files": [os.path.basename(p) for p in todo], "done": len(paths) - len(todo)}  # fmt: skip


def step_move(run: tasks.Run) -> dict:
    a = run.args
    try:
        p = plan(run.settings, a["folder"], a["albums"], a.get("move"), a.get("name") or "")
    except Refused as e:
        raise tasks.Stopped(f"{e.rule}: {e.detail}; nothing moved") from None
    lib = doubles.open_library(run.settings)
    album = lib.get_album(p["move"])
    picks.makedirs_as(p["to"])
    log = os.path.join(work_dir(run.settings), "splits", "moves.tsv")
    moved = 0
    with lib.transaction():
        for i in album.items():
            src = os.fsdecode(i.path)
            if os.path.dirname(src) != p["folder"]:
                continue
            dst = os.path.join(p["to"], os.path.basename(src))
            os.rename(src, dst)
            i.path = os.fsencode(dst)
            i.store()
            picks.append_tsv(log, [[db.now(), f"split:{run.id}", src, dst]])
            moved += 1
    now = doubles.describe(lib.get_album(p["move"]))
    wrong = [x for x in now["paths"] if os.path.dirname(x) != p["to"] or not os.path.isfile(x)]
    out = {"album": p["move"], "to": p["to"], "moved": moved, "already": p["done"], "wrong": wrong[:5]}
    tasks.event(run.conn, "split album moved", run.task["who"], run.id, **out)
    if wrong:
        raise tasks.Stopped(f"album {p['move']}: {len(wrong)} files not where beets says, e.g. {wrong[0]}")
    navidrome.request_scan(run.conn, run.settings, who=run.task["who"])
    return out


def step_double(run: tasks.Run) -> dict:
    if not run.args.get("double"):
        return {"double": None}
    ids = sorted(int(x) for x in run.args["albums"])
    lib = doubles.open_library(run.settings)
    albums = [lib.get_album(i) for i in ids]
    if any(a is None for a in albums):
        raise tasks.Stopped(f"an album of {ids} is no longer in beets")
    ds = [doubles.describe(a) for a in albums]
    dirs = [os.path.normpath(d["dir"]) for d in ds]
    if len(set(dirs)) < len(dirs):
        raise tasks.Stopped(f"albums {ids} still share a folder: move one out first")
    library_dir = str(run.settings.library_dir or "")
    ann = doubles.load_annotations(os.path.join(work_dir(run.settings), "doubles", "navidrome-annotations.tsv"),
                                   library_dir)  # fmt: skip
    origins = compare.Origins(run.settings)
    for d in ds:
        d["hash"] = doubles.hashes(d["paths"])
        d["origin"] = origins.of_paths(d["paths"])
    keep = doubles.judge(ds, ann)
    extras = [d for d in ds if d is not keep]
    note = "; ".join(f"album {d['album_id']}: {d['note']}" for d in extras if d["note"])
    key = "split:" + "+".join(str(i) for i in ids)
    what = doubles.save(run.conn, key, "split", [doubles.stored(d) for d in ds], doubles.row_verdict(extras),
                        keep["id"], note, doubles.row_state(extras))  # fmt: skip
    row = run.conn.execute("SELECT id, state, verdict FROM doubles WHERE mbid = ? AND source = 'split'"
                           " ORDER BY id DESC LIMIT 1", (key,)).fetchone()  # fmt: skip
    out = {"double": row["id"], "row": what, "state": row["state"], "verdict": row["verdict"], "keep": keep["id"]}
    tasks.event(run.conn, "split album on doubles", run.task["who"], run.id, **out)
    return out


tasks.kind(KIND, [("move", step_move), ("double", step_double)], setup=lock_setup, teardown=teardown)


def queue(conn, folder: str, albums: list[int], move: int | None, name: str, double: bool, who: str = "") -> int:
    return tasks.enqueue(conn, KIND, {"folder": folder, "albums": [int(x) for x in albums], "move": move,
                                      "name": name, "double": bool(double)}, who=who)  # fmt: skip
