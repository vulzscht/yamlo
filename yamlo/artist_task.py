"""The artist task: one artist folder through the pipeline, one task step per
pipeline step (decode ... tidy), then `finish`. The worker commits each
step, so a restart resumes at the next one, as `yamlo artist --from` does
by hand.

Arguments: artist (the folder's name under the music root), and the
pipeline's options: accept_decode, as_is, sets, plugins, identify, plan.

- The task takes the work dir's lock with its own id as the holder, so the
  same task takes it back after a restart, and no other run (another task,
  or `yamlo artist` by hand, or the older scripts sharing the lock file)
  runs beside it. It gives the lock back when it ends or stops.
- A pipeline stop (a file that does not decode, a failed check, the space
  floor) stops the task at that step; the artist's status says
  `stopped:<step>` and the note says why. `tasks.resume` puts it back.
- A plan (plan=True) writes under <data_dir>/plans/<artist>, takes no lock
  and leaves the artist's status alone.

The artist's status after a run: `imported` when every album went into the
library, `parked` when some wait in the inbox for a person. Those get their
review cards here, and an `identify` task looks for their releases
(cards.py). A `leftovers` task then clears the artist's folder of what the
downloads have too (leftovers.py), and Navidrome is asked to look for new
files.
"""

import json
import logging
import os

from . import cards, db, leftovers, navidrome, tasks
from .pipeline import STEPS, Locked, Options, Pipeline, Stop, lock, lock_holder

log = logging.getLogger("yamlo.artist")


def set_artist(conn, name: str, status: str, note: str | None = None, task_id: int | None = None) -> None:
    conn.execute(
        """INSERT INTO artists (name, status, note, task_id, updated) VALUES (?, ?, ?, ?, ?)
           ON CONFLICT (name) DO UPDATE SET status = excluded.status,
               note = COALESCE(?, artists.note), task_id = COALESCE(excluded.task_id, artists.task_id),
               updated = excluded.updated""",
        (name, status, note or "", task_id, db.now(), note),
    )


def options(args: dict) -> Options:
    return Options(
        plan=bool(args.get("plan")),
        accept_decode=bool(args.get("accept_decode")),
        as_is=bool(args.get("as_is")),
        sets=dict(args.get("sets") or {}),
        plugins=args.get("plugins"),
        identify=args.get("identify", True),
    )


def _holder(run: tasks.Run) -> str:
    return f"task:{run.id}"


def _why(step: str, e: Exception) -> str:
    """A stop's note, named by its step once (most stops name it already)."""
    msg = str(e)
    return msg if msg.startswith(f"{step}:") else f"{step}: {msg}"


def setup(run: tasks.Run, first: str) -> None:
    s, artist = run.settings, run.args["artist"]
    opts = options(run.args)
    out = os.path.join(str(s.data_dir), "plans", artist) if opts.plan else None
    if not opts.plan:
        work = str(s.work_dir) if s.work_dir else os.path.join(str(s.music_root), "_yamlo")
        try:
            run.ctx["lock"] = lock(work, artist, holder=_holder(run))
        except Locked as e:
            raise tasks.Stopped(str(e)) from None
    try:
        p = Pipeline(s, artist, opts, out, say=lambda m: log.info("%s", m))
    except SystemExit as e:  # a plan's output under the music root, ...
        raise tasks.Stopped(str(e)) from None
    p.conn = run.conn
    run.ctx["p"] = p
    if not opts.plan:
        set_artist(run.conn, artist, f"running:{first}", "", run.id)
    start = first if first in STEPS else STEPS[-1]
    try:
        p.begin(start, resume=bool(tasks.done_steps(run.conn, run.id)))
    except SystemExit as e:  # no such folder
        raise tasks.Stopped(str(e)) from None
    except Stop as e:
        p.stopped(start, e)
        raise tasks.Stopped(_why(start, e)) from None
    # a step a person accepted instead of running (resume with skip) stays
    # on the artist's record, with who and what
    for r in run.conn.execute("SELECT step, result FROM task_steps WHERE task_id = ?", (run.id,)):
        res = json.loads(r["result"] or "{}")
        if "skipped_by" in res:
            what = (res.get("note") or "").split(";")[0]
            note = f"{r['step']} accepted by {res['skipped_by'] or 'someone'}" + (f" ({what})" if what else "")
            if note not in p.notes:
                p.notes.append(note[:300])
    p.status(notes=p.notes)


def _step(name: str):
    def fn(run: tasks.Run) -> dict:
        p = run.ctx["p"]
        if not p.opts.plan:
            set_artist(run.conn, p.artist, f"running:{name}")
        try:
            note = p.run_step(name)
        except Stop as e:
            p.stopped(name, e)
            raise tasks.Stopped(_why(name, e)) from None
        return {"note": note} if note else {}

    return fn


def finish(run: tasks.Run) -> dict:
    p = run.ctx["p"]
    made = {} if p.opts.plan else cards.make(run.conn, run.settings, p.artist, run.task["who"], p.opts.identify)
    if made.get("cards"):
        p.say(f"cards: {made['cards']} albums wait on the review page")
    status = p.finish()
    st = p.read_status()
    if p.opts.plan:
        return {"status": status, "stops": st.get("stops", [])}
    parked = p.parked()
    set_artist(run.conn, p.artist, "parked" if parked else "imported", st.get("note", ""))
    if os.path.isdir(p.src):  # a task of its own: this one could not be taken up again without the folder
        tasks.enqueue(run.conn, leftovers.KIND, {"artist": p.artist}, who=run.task["who"])
    return {"status": status, "parked": parked, "note": st.get("note", ""), **made}


def teardown(run: tasks.Run, outcome: str, step: str, note: str) -> None:
    p = run.ctx.get("p")
    if p is not None and not p.log.closed:
        if outcome in ("stopped", "failed"):
            p.say(f"{outcome.upper()} at {step}: {note}")
            p.status(status=f"{outcome}:{step}", note=note[:300])
        p.log.close()
    if outcome == "interrupted":
        return  # still running: the next worker takes it over, lock and all
    lk = run.ctx.get("lock")
    if lk and lock_holder(os.path.dirname(lk)).split("\t")[1:2] == [_holder(run)]:
        os.unlink(lk)
    if p is not None and not p.opts.plan and outcome in ("stopped", "failed"):
        set_artist(run.conn, p.artist, f"{outcome}:{step}", note[:1000])
    # stopped in the import or later, there are new albums too
    if p is not None and not p.opts.plan and step not in STEPS[: STEPS.index("import")]:
        navidrome.request_scan(run.conn, run.settings, who=_holder(run))


tasks.kind("artist", [(s, _step(s)) for s in STEPS] + [("finish", finish)], setup=setup, teardown=teardown)


def queue(conn, artist: str, who: str = "", **opts) -> int:
    """An artist task; refused while that artist has one queued or running."""
    open_ = conn.execute(
        "SELECT id FROM tasks WHERE kind = 'artist' AND state IN ('queued', 'running')"
        " AND json_extract(args, '$.artist') = ? AND COALESCE(json_extract(args, '$.plan'), 0) = ?",
        (artist, 1 if opts.get("plan") else 0),
    ).fetchone()
    if open_:
        raise ValueError(f"{artist} has task {open_['id']} open already")
    tid = tasks.enqueue(conn, "artist", {"artist": artist, **opts}, who=who)
    if not opts.get("plan"):
        conn.execute("UPDATE artists SET task_id = ?, updated = ? WHERE name = ?", (tid, db.now(), artist))
    return tid


def summary(conn, task_id: int) -> dict:
    """A task's steps and results, for the page and the API."""
    t = tasks.get(conn, task_id)
    if t is None:
        return {}
    steps = [
        {"step": r["step"], "result": json.loads(r["result"] or "{}"), "finished": r["finished"]}
        for r in conn.execute("SELECT * FROM task_steps WHERE task_id = ? ORDER BY finished, rowid", (task_id,))
    ]
    return {k: t[k] for k in t.keys()} | {"args": json.loads(t["args"] or "{}"), "steps": steps}
