"""Deletes: every deletion is planned first, then run by a person.

A plan (task kind `delete-plan`) writes one row with the exact list of what
would go (files with their sizes, folders that would be empty, or the
database rows) and the checks that passed. Nothing is deleted then. The
person reads the list and runs it (task kind `delete-run`): each listed file
is checked again (still there, the same size) and exactly the list goes,
nothing more. A file that changed since the plan stops the run with nothing
deleted. Only a signed-in person can start a run; an agent's token can plan
but never run (`delete-needs-a-person`).

Kinds register themselves with `kind()`. Here:
  library-remove   an album taken back from the library (an undo): beets'
                   database rows for its folder; no file goes
  free-originals   an artist's disc images and other originals kept since
                   their split or conversion, once every output of theirs
                   is verified where it is now; and the artist's own folder
                   when only system clutter is left in it
And in doubles.py: `doubles-quarantine` (album folders moved into the
quarantine, their beets rows removed; a plan lists `moves`) and
`doubles-free` (a quarantined folder whose audio is all in the kept copy).
"""

import json
import logging
import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass

from . import db, tasks

log = logging.getLogger("yamlo.deletes")


@dataclass
class Kind:
    name: str
    # (conn, settings, target) -> {"files": [{path, size}], "dirs": [...], "summary": str, ...}
    plan: Callable
    # (conn, settings, row, plan) -> dict; default: delete the listed files and empty folders
    run: Callable | None = None
    # (conn, settings, row, plan, result) -> None: what follows (an artist's status)
    after: Callable | None = None
    # whether the run takes the work dir's lock (it changes the collection)
    lock: bool = True


KINDS: dict[str, Kind] = {}


def kind(name: str, plan, run=None, after=None, lock: bool = True) -> Kind:
    KINDS[name] = Kind(name, plan, run, after, lock)
    return KINDS[name]


def get(conn, delete_id: int):
    return conn.execute("SELECT * FROM deletes WHERE id = ?", (delete_id,)).fetchone()


def label(target: str, plan: dict) -> str:
    """What a person recognises: the albums a plan touches ("artist - album"),
    else its target (a path, an artist)."""
    names = [f"{r.get('albumartist') or '?'} - {r.get('album') or '?'}" for r in plan.get("rows", [])]
    if not names:
        return target
    return "; ".join(names[:3]) + (f" (+{len(names) - 3} more)" if len(names) > 3 else "")


def plan_task(conn, task_id: int) -> tuple[str, int | None]:
    """A delete-plan task's state and the delete row it made, if any."""
    t = tasks.get(conn, task_id)
    if t is None or t["kind"] != "delete-plan":
        return "unknown", None
    for r in conn.execute("SELECT result FROM task_steps WHERE task_id = ?", (task_id,)):
        did = json.loads(r["result"] or "{}").get("delete")
        if did:
            return t["state"], int(did)
    return t["state"], None


def view(row, files: bool = False, limit: int = 500) -> dict:
    d = {k: row[k] for k in row.keys() if k not in ("plan", "result")}
    plan = json.loads(row["plan"] or "{}")
    d["summary"] = plan.get("summary", "")
    d["checks"] = plan.get("checks", [])
    d["result"] = json.loads(row["result"] or "{}")
    d["label"] = label(row["target"], plan)
    d["move_bytes"] = sum(int(m.get("bytes") or 0) for m in plan.get("moves", []))
    d["moves"] = len(plan.get("moves", []))
    if files:
        d["files_list"] = plan.get("files", [])[:limit]
        d["dirs_list"] = plan.get("dirs", [])[:limit]
        d["rows_list"] = plan.get("rows", [])[:limit]
        d["moves_list"] = [{k: m.get(k) for k in ("from", "to", "album_id", "why", "bytes")}
                           for m in plan.get("moves", [])[:limit]]  # fmt: skip
        d["more"] = max(0, len(plan.get("files", [])) - limit)
    return d


def plan_now(conn, settings, kind_name: str, target: str, who: str = "") -> int:
    """Make the plan here (in the worker) and store it; its row id. Any open
    plan of the same kind and target is cancelled: the newest one counts."""
    k = KINDS[kind_name]
    p = k.plan(conn, settings, target)
    files = p.get("files", [])
    nbytes = sum(int(f.get("size", 0)) for f in files)
    state = "planned" if files or p.get("dirs") or p.get("rows") else "nothing"
    conn.execute(
        "UPDATE deletes SET state = 'cancelled' WHERE kind = ? AND target = ? AND state = 'planned'",
        (kind_name, target),
    )
    cur = conn.execute(
        """INSERT INTO deletes (kind, target, plan, files, bytes, state, planned_by, planned_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (kind_name, target, json.dumps(p, ensure_ascii=False), len(files), nbytes, state, who, db.now()),
    )
    tasks.event(conn, "delete planned", who, kind=kind_name, target=target, files=len(files), bytes=nbytes)
    return int(cur.lastrowid)


def remove_listed(plan: dict) -> dict:
    """The default run: every listed file checked again, then deleted; then
    the listed folders, deepest first, each only when empty."""
    changed = []
    for f in plan.get("files", []):
        try:
            st = os.lstat(f["path"])
        except FileNotFoundError:
            changed.append(f"gone: {f['path']}")
            continue
        if st.st_size != int(f.get("size", -1)):
            changed.append(f"size changed: {f['path']}")
    if changed:
        raise tasks.Stopped(f"changed since the plan, nothing deleted: {'; '.join(changed[:10])}")
    n = nbytes = 0
    for f in plan.get("files", []):
        os.unlink(f["path"])
        n += 1
        nbytes += int(f["size"])
    dirs = 0
    for d in sorted(plan.get("dirs", []), key=lambda p: p.count(os.sep), reverse=True):
        try:
            os.rmdir(d)
            dirs += 1
        except OSError:
            pass  # not empty (something new in it) or gone: it stays
    return {"files": n, "bytes": nbytes, "dirs": dirs}


# --- the tasks ---------------------------------------------------------------------


def step_plan(run: tasks.Run) -> dict:
    kname, target = run.args["kind"], run.args["target"]
    if kname not in KINDS:
        raise tasks.Stopped(f"no delete kind {kname}")
    did = plan_now(run.conn, run.settings, kname, target, run.task["who"])
    row = get(run.conn, did)
    return {"delete": did, "state": row["state"], "files": row["files"], "bytes": row["bytes"]}


def _setup_run(run: tasks.Run, first: str) -> None:
    row = get(run.conn, int(run.args["delete"]))
    if row is None or row["state"] != "planned":
        state = row["state"] if row else "not there"
        raise tasks.Stopped(f"delete {run.args['delete']} is {state}: only a planned one runs")
    if KINDS[row["kind"]].lock:
        from .pipeline import Locked, lock, work_dir

        try:
            run.ctx["lock"] = lock(work_dir(run.settings), "delete", holder=f"task:{run.id}")
        except Locked as e:
            raise tasks.Stopped(str(e)) from None
    run.conn.execute("UPDATE deletes SET state = 'running', ran_by = ? WHERE id = ?", (run.task["who"], row["id"]))


def step_run(run: tasks.Run) -> dict:
    row = get(run.conn, int(run.args["delete"]))
    k = KINDS[row["kind"]]
    plan = json.loads(row["plan"])
    result = (k.run or (lambda c, s, r, p: remove_listed(p)))(run.conn, run.settings, row, plan)
    run.conn.execute(
        "UPDATE deletes SET state = 'ran', ran_at = ?, result = ? WHERE id = ?",
        (db.now(), json.dumps(result, ensure_ascii=False), row["id"]),
    )
    if k.after:
        k.after(run.conn, run.settings, row, plan, result)
    tasks.event(run.conn, "delete ran", run.task["who"], run.id, kind=row["kind"], target=row["target"], **result)
    return result


def _teardown_run(run: tasks.Run, outcome: str, step: str, note: str) -> None:
    lk = run.ctx.get("lock")
    if lk and outcome != "interrupted":
        from .pipeline import lock_holder

        if lock_holder(os.path.dirname(lk)).split("\t")[1:2] == [f"task:{run.id}"]:
            os.unlink(lk)
    if outcome in ("stopped", "failed"):
        run.conn.execute(
            "UPDATE deletes SET state = 'failed', result = ? WHERE id = ? AND state = 'running'",
            (json.dumps({"note": note[:1000]}, ensure_ascii=False), int(run.args["delete"])),
        )


tasks.kind("delete-plan", [("plan", step_plan)])
tasks.kind("delete-run", [("run", step_run)], setup=_setup_run, teardown=_teardown_run)


AS_WORDS = {"ran": "has run already", "cancelled": "was cancelled", "failed": "failed: see its result",
            "nothing": "had nothing to do"}  # fmt: skip


def runs_waiting(conn) -> dict[int, int]:
    """delete id -> its delete-run task, while that task is queued or running."""
    rows = conn.execute(
        "SELECT id, json_extract(args, '$.delete') AS d FROM tasks"
        " WHERE kind = 'delete-run' AND state IN ('queued', 'running')"
    ).fetchall()
    return {int(r["d"]): int(r["id"]) for r in rows if r["d"] is not None}


def queue_run(conn, delete_id: int, who: str) -> int:
    return queue_runs(conn, [delete_id], who)[0]


def queue_runs(conn, delete_ids: list[int], who: str) -> list[int]:
    """A delete-run task for each of these plans, in this order; when one of
    them cannot run, none is queued."""
    ids, wrong = list(dict.fromkeys(delete_ids)), []
    conn.execute("BEGIN IMMEDIATE")
    try:
        waiting = runs_waiting(conn)
        for i in ids:
            row = get(conn, i)
            if row is None or row["state"] != "planned":
                state = AS_WORDS.get(row["state"], f"is {row['state']}") if row else "is not there"
                wrong.append(f"delete {i} {state}: only a planned one runs")
            elif i in waiting:
                wrong.append(f"delete {i} is queued already")
        if wrong:
            raise ValueError("; ".join(wrong))
        out = [tasks.enqueue(conn, "delete-run", {"delete": i}, who=who) for i in ids]
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return out


def cancel(conn, delete_id: int, who: str) -> bool:
    cur = conn.execute("UPDATE deletes SET state = 'cancelled' WHERE id = ? AND state = 'planned'", (delete_id,))
    if cur.rowcount:
        tasks.event(conn, "delete cancelled", who, delete=delete_id)
    return bool(cur.rowcount)


# --- library-remove: an album's rows in beets' database ---------------------------------


def _beets(settings):
    from .pipeline import make_beets

    return make_beets(settings, str(settings.music_root or ""))


def _library_rows(beets, folder: str) -> list[dict]:
    r = beets.run(["ls", "-a", "-f", "$id\t$albumartist\t$album\t$path", f"path:{folder}"])
    out = []
    for line in r.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) == 4:
            out.append({"album_id": parts[0], "albumartist": parts[1], "album": parts[2], "path": parts[3]})
    return out


def plan_library_remove(conn, settings, folder: str) -> dict:
    beets = _beets(settings)
    rows = _library_rows(beets, folder)
    audio = [n for n in (os.listdir(folder) if os.path.isdir(folder) else []) if not n.startswith(".")]
    checks = ["the album's files are no longer in its library folder" if not audio
              else f"{len(audio)} files still in the library folder: only its database rows would go"]  # fmt: skip
    return {"summary": f"beets' database rows for {folder} (no file is deleted)", "rows": rows, "checks": checks,
            "folder": folder}  # fmt: skip


def run_library_remove(conn, settings, row, plan) -> dict:
    beets = _beets(settings)
    now = _library_rows(beets, plan["folder"])
    if {r["album_id"] for r in now} != {r["album_id"] for r in plan.get("rows", [])}:
        raise tasks.Stopped("beets' rows for that folder changed since the plan: plan it again")
    r = beets.run(["remove", "-f", f"path:{plan['folder']}"])
    if r.returncode != 0:
        raise tasks.Stopped(f"beet remove exited {r.returncode}")
    left = _library_rows(beets, plan["folder"])
    if left:
        raise tasks.Stopped(f"{len(left)} rows still listed after the remove")
    return {"rows": len(now), "files": 0, "bytes": 0}


kind("library-remove", plan_library_remove, run=run_library_remove)


# --- free-originals: an artist's originals once their outputs are verified -------------


def _state_dir(settings, artist: str) -> str:
    from .pipeline import work_dir

    return os.path.join(work_dir(settings), artist)


def _clutter_only(folder: str) -> tuple[bool, list[dict], list[str]]:
    """(only system clutter in it, its files, its folders) for the artist's
    own folder."""
    from .library_files import CLUTTER_DIRS, clutter

    files, dirs = [], []
    for dp, _, fns in os.walk(folder):
        dirs.append(dp)
        for n in fns:
            p = os.path.join(dp, n)
            in_clutter_dir = any(part in CLUTTER_DIRS for part in os.path.relpath(p, folder).split(os.sep)[:-1])
            if not (clutter(n) or in_clutter_dir):
                return False, [], []
            files.append({"path": p, "size": os.lstat(p).st_size})
    return True, files, dirs


def plan_free_originals(conn, settings, artist: str) -> dict:
    row = conn.execute("SELECT status FROM artists WHERE name = ?", (artist,)).fetchone()
    if row is None or row["status"] not in ("imported", "parked", "freed"):
        status = row["status"] if row else "not in the queue"
        return {"summary": f"{artist} is {status}: originals are freed after an artist's run ends", "files": []}
    from .normalise.apply import Ctx, verify

    state = _state_dir(settings, artist)
    norm = os.path.join(state, "normalise")
    files, checks, dirs = [], [], []
    if os.path.exists(os.path.join(norm, "done.tsv")):
        share = str(settings.music_root)
        follow = [os.path.join(state, "beets", "moves.tsv"), os.path.join(state, "parked.tsv"),
                  os.path.join(os.path.dirname(state), "doubles", "quarantined.tsv")]  # fmt: skip
        out = verify(Ctx(norm, share, state), follow=follow, delete_verified=False)
        ok = [r for r, problems in out if not problems]
        bad = [(r, problems) for r, problems in out if problems]
        for r in ok:
            for m in json.loads(r[7]):
                if os.path.isfile(m):
                    files.append({"path": m, "size": os.lstat(m).st_size})
        checks.append(f"{len(ok)} ops verified (every output present where it is now, FLAC/WavPack decode)")
        if bad:
            checks.append(f"{len(bad)} ops not verified: their originals stay (verify.tsv)")
        originals = os.path.join(norm, "originals")
        if files and os.path.isdir(originals):
            # the folders the deleted originals leave empty (only when some go)
            dirs += [dp for dp, _, _ in os.walk(originals)]
    else:
        checks.append("nothing was split or converted: no originals")
    root = os.path.join(str(settings.music_root), artist)
    if os.path.isdir(root):
        only, cfiles, cdirs = _clutter_only(root)
        if only:
            files += cfiles
            dirs += cdirs
            checks.append(f"{root}: only system clutter left ({len(cfiles)} files): the folder goes too")
        else:
            checks.append(f"{root}: still holds files: it stays")
    gb = sum(f["size"] for f in files) / 1e9
    return {"summary": f"{artist}: {len(files)} files, {gb:.2f} GB of verified originals and clutter",
            "files": files, "dirs": dirs, "checks": checks, "artist": artist}  # fmt: skip


def after_free_originals(conn, settings, row, plan, result) -> None:
    from .artist_task import set_artist

    if not any("not verified" in c for c in plan.get("checks", [])):
        set_artist(conn, plan["artist"], "freed", f"originals freed: {result['bytes'] / 1e9:.2f} GB")


kind("free-originals", plan_free_originals, after=after_free_originals)


# --- planning from a running task (an undo plans its library-remove) --------------------


def plan_quietly(conn, settings, kind_name: str, target: str, who: str = "") -> int | None:
    """A plan made as a side effect of another step: its failure is logged by
    type, not raised (the step itself succeeded)."""
    try:
        return plan_now(conn, settings, kind_name, target, who)
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        log.warning("plan %s %s failed: %s", kind_name, target, type(e).__name__)
        return None
