"""Tasks: a kind, its arguments, and ordered steps. Each step's result is
committed before the next starts, so a task that a crash or a restart
interrupted resumes at its first unfinished step.

A step is a function of one `Run` (the task, its arguments, the settings,
and `ctx`, a dict that lives while one worker runs the task). A kind may
have a `setup`, run before the first step a worker runs, and a `teardown`,
run after the last, with the outcome.

Outcomes:
- done        every step finished;
- stopped     a step raised `Stopped` (the work found something a person
              must look at), or a person asked for a stop between steps;
              `resume` puts it back in the queue at the same step;
- failed      a step raised anything else; the error names its type only
              (a message can quote a value that must not be shown);
- interrupted the worker is shutting down: the task stays `running` and
              the next worker takes it over at its next step (or at the same
              step, when a long step raised `Interrupted`).
"""

import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field

from . import db


class Stopped(Exception):  # noqa: N818 -- an outcome, not an error
    """The task stops here for a person to look; the message says why."""


class Interrupted(Exception):  # noqa: N818 -- an outcome, not an error
    """A long step ends early because the worker is shutting down: the step
    is not recorded as done, and the next worker runs it again (a step that
    keeps its own progress goes on where it was)."""


@dataclass
class Run:
    conn: sqlite3.Connection
    task: sqlite3.Row
    args: dict
    settings: object = None
    ctx: dict = field(default_factory=dict)
    # true once the worker is shutting down: a long step checks it between
    # its own units of work and raises Interrupted
    stopping: Callable[[], bool] = lambda: False

    @property
    def id(self) -> int:
        return int(self.task["id"])


Step = tuple[str, Callable[[Run], dict | None]]


@dataclass
class Kind:
    steps: list[Step]
    setup: Callable[[Run, str], None] | None = None  # (run, first step to run)
    teardown: Callable[[Run, str, str, str], None] | None = None  # (run, outcome, step, note)

    @property
    def names(self) -> list[str]:
        return [n for n, _ in self.steps]


KINDS: dict[str, Kind] = {}


def kind(name: str, steps: list[Step], setup=None, teardown=None) -> Kind:
    KINDS[name] = Kind(steps, setup, teardown)
    return KINDS[name]


kind("noop", [("first", lambda run: {"ok": True}), ("second", lambda run: {"ok": True})])


def event(conn: sqlite3.Connection, kind_name: str, who: str = "", task_id: int | None = None,
          artist: str | None = None, **detail) -> None:  # fmt: skip
    conn.execute(
        "INSERT INTO events (ts, who, kind, task_id, artist, detail) VALUES (?, ?, ?, ?, ?, ?)",
        (db.now(), who, kind_name, task_id, artist, json.dumps(detail, ensure_ascii=False)),
    )


def enqueue(conn: sqlite3.Connection, kind_name: str, args: dict | None = None, who: str = "") -> int:
    if kind_name not in KINDS:
        raise ValueError(f"unknown task kind: {kind_name}")
    t = db.now()
    cur = conn.execute(
        "INSERT INTO tasks (kind, args, state, who, created, updated) VALUES (?, ?, 'queued', ?, ?, ?)",
        (kind_name, json.dumps(args or {}, ensure_ascii=False), who, t, t),
    )
    tid = int(cur.lastrowid)
    event(conn, "queued", who, tid, (args or {}).get("artist"), task_kind=kind_name, args=args or {})
    return tid


def get(conn: sqlite3.Connection, task_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()


def request_stop(conn: sqlite3.Connection, task_id: int, who: str = "") -> bool:
    """The task ends after its current step (a queued one is stopped at once)."""
    t = get(conn, task_id)
    if t is None or t["state"] not in ("queued", "running"):
        return False
    if t["state"] == "queued":
        conn.execute("UPDATE tasks SET state = 'stopped', note = ?, updated = ? WHERE id = ?",
                     (f"stopped by {who or 'someone'} before it started", db.now(), task_id))  # fmt: skip
    else:
        conn.execute("UPDATE tasks SET stop_requested = 1, updated = ? WHERE id = ?", (db.now(), task_id))
    event(conn, "stop requested", who, task_id, json.loads(t["args"] or "{}").get("artist"))
    return True


def resume(conn: sqlite3.Connection, task_id: int, who: str = "", args: dict | None = None,
           skip: str | None = None) -> bool:  # fmt: skip
    """A stopped or failed task back in the queue, at the step it stopped
    at. args: merged into its arguments (accept_decode, ...). skip: that
    step counts as done, with who skipped it (a person accepted what it
    found)."""
    t = get(conn, task_id)
    if t is None or t["state"] not in ("stopped", "failed"):
        return False
    merged = {**json.loads(t["args"] or "{}"), **(args or {})}
    conn.execute("BEGIN IMMEDIATE")
    try:
        if skip:
            if skip not in KINDS[t["kind"]].names:
                raise ValueError(f"no step {skip} in {t['kind']}")
            conn.execute(
                "INSERT OR IGNORE INTO task_steps (task_id, step, result, finished) VALUES (?, ?, ?, ?)",
                (task_id, skip, json.dumps({"skipped_by": who, "note": t["note"]}), db.now()),
            )
        conn.execute(
            """UPDATE tasks SET state = 'queued', args = ?, error = NULL, note = '', stop_requested = 0,
               worker = NULL, updated = ? WHERE id = ?""",
            (json.dumps(merged, ensure_ascii=False), db.now(), task_id),
        )
        event(conn, "resumed", who, task_id, merged.get("artist"), args=args or {}, skip=skip)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return True


def counts(conn: sqlite3.Connection) -> dict[str, int]:
    return {r["state"]: r["n"] for r in conn.execute("SELECT state, COUNT(*) AS n FROM tasks GROUP BY state")}


def done_steps(conn: sqlite3.Connection, task_id: int) -> set[str]:
    return {r["step"] for r in conn.execute("SELECT step FROM task_steps WHERE task_id = ?", (task_id,))}


def setting(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(conn: sqlite3.Connection, key: str, value: str, who: str = "") -> None:
    conn.execute(
        "INSERT INTO app_settings (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
    event(conn, "setting", who, key=key, value=value)
