"""The worker: takes queued tasks one at a time and runs their steps.

- A heartbeat row says it is alive. A task left `running` by a worker whose
  heartbeat went stale (a crash, a killed pod) goes back to `queued`, and
  its next run starts at its first unfinished step.
- SIGTERM ends the worker after the current step: the step is committed,
  the task stays `running` with this worker's name, and the next worker
  takes it over once the heartbeat is stale, or at once on its own start
  when the name is its own.
- A person's stop request ends the task between steps, as `stopped`.
- With the loop on (app setting `loop`), an idle worker queues the
  smallest queued artist.
- Schedules (table `schedules`) queue their task when its time comes. The
  built-in ones are seeded at the worker's start (`ensure_schedules`),
  switched on or off by the deployment's settings.
- After a task that left albums the Covers page does not have, a
  covers-new task is queued.
"""

import json
import logging
import signal
import socket
import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta

from . import (
    artist_task,  # noqa: F401  (registers the artist kind)
    artists,  # noqa: F401  (registers the scan kind)
    audit,
    bring,  # noqa: F401  (registers the compare, bring and put-back kinds and the replaced delete kind)
    cards,
    cleanup,  # noqa: F401  (registers the cleanup kind and the clean-up delete kind)
    covers,
    db,
    deletes,  # noqa: F401  (registers the delete kinds)
    doubles,  # noqa: F401  (registers doubles-plan and the doubles delete kinds)
    intake,  # noqa: F401  (registers the intake kind)
    leftovers,  # noqa: F401  (registers the leftovers kind)
    navidrome,  # noqa: F401  (registers the navidrome-scan kind)
    picks,  # noqa: F401  (registers the import-picks kind)
    play,
    play_over,  # noqa: F401  (registers its delete kind)
    releases,
    rematch,  # noqa: F401  (registers the rematch kind)
    split_pair,  # noqa: F401  (registers the split-pair kind)
    splits,  # noqa: F401  (registers the split-albums and set-albumartist kinds)
    suspects,  # noqa: F401  (registers the library-check kind)
    swaps,  # noqa: F401  (registers the swaps-look kind and the image-swap delete kind)
    tasks,
)
from .identify import task as _identify_task  # noqa: F401  (registers the identify kind)
from .rebuild import save as rebuild
from .settings import Settings
from .wholes import later as _later  # noqa: F401  (registers the kinds of the whole discs, their delete too)

log = logging.getLogger("yamlo.worker")

# the built-in schedules: name -> (task kind, every so many minutes, whether
# the settings let it run)
SCAN_LOOK_SECONDS = 15  # between two looks whether Navidrome is done scanning
SCHEDULES = {
    "intake": (intake.KIND, intake.SCHEDULE_MINUTES, intake.configured),
    "audit": (audit.KIND, audit.SCHEDULE_MINUTES, audit.configured),
    "cards": (cards.KIND, cards.SCHEDULE_MINUTES, cards.configured),
    "play": (play.MARKED, play.SCHEDULE_MINUTES, play.configured),
    "rebuild": (rebuild.KIND, rebuild.SCHEDULE_MINUTES, rebuild.configured),
    "releases": (releases.KIND, releases.SCHEDULE_MINUTES, releases.configured),
}


def ensure_schedules(conn: sqlite3.Connection, settings: Settings) -> None:
    """Each built-in schedule has its row; enabled exactly when the settings
    it needs are there (the deployment's settings switch it). A row's
    interval and last run stay as they are."""
    for name, (kind_name, every, ready) in SCHEDULES.items():
        conn.execute(
            """INSERT INTO schedules (name, task_kind, args, every_minutes, enabled) VALUES (?, ?, '{}', ?, ?)
               ON CONFLICT (name) DO UPDATE SET enabled = excluded.enabled""",
            (name, kind_name, every, 1 if ready(settings) else 0),
        )


class Worker:
    def __init__(self, settings: Settings, name: str | None = None):
        self.settings = settings
        self.name = name or socket.gethostname()
        self.stop = threading.Event()
        self.scan_look = 0.0
        self.conn = db.open_db(settings.app_db)

    def heartbeat(self) -> None:
        self.conn.execute(
            "INSERT INTO workers (name, seen) VALUES (?, ?) ON CONFLICT (name) DO UPDATE SET seen = excluded.seen",
            (self.name, db.now()),
        )

    def recover(self) -> int:
        """Back to `queued`: tasks of this worker's name (it restarted), and
        tasks of workers whose heartbeat is stale or missing."""
        cutoff = (datetime.now(UTC) - timedelta(seconds=self.settings.worker_stale_seconds)).isoformat(
            timespec="seconds"
        )
        cur = self.conn.execute(
            """UPDATE tasks SET state = 'queued', worker = NULL, updated = ?
               WHERE state = 'running' AND (
                   worker = ? OR worker IS NULL
                   OR worker NOT IN (SELECT name FROM workers WHERE seen >= ?))""",
            (db.now(), self.name, cutoff),
        )
        if cur.rowcount:
            log.info("resumed %d interrupted task(s)", cur.rowcount)
        return cur.rowcount

    def claim(self) -> sqlite3.Row | None:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute("SELECT * FROM tasks WHERE state = 'queued' ORDER BY id LIMIT 1").fetchone()
            if row is None:
                self.conn.execute("COMMIT")
                return None
            self.conn.execute(
                "UPDATE tasks SET state = 'running', worker = ?, updated = ? WHERE id = ?",
                (self.name, db.now(), row["id"]),
            )
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise
        return self.conn.execute("SELECT * FROM tasks WHERE id = ?", (row["id"],)).fetchone()

    def run_task(self, task: sqlite3.Row) -> str:
        k = tasks.KINDS.get(task["kind"])
        if k is None:
            self._finish(task["id"], "failed", error=f"unknown task kind: {task['kind']}")
            return "failed"
        run = tasks.Run(self.conn, task, json.loads(task["args"] or "{}"), self.settings, stopping=self.stop.is_set)
        done = tasks.done_steps(self.conn, task["id"])
        todo = [(n, fn) for n, fn in k.steps if n not in done]
        outcome, step, note = "done", "", ""
        try:
            if todo and k.setup:
                step = todo[0][0]
                k.setup(run, step)
            for name, fn in todo:
                step = name
                if self.stop.is_set():
                    log.info("task %d: stopping before step %s", task["id"], name)
                    outcome = "interrupted"
                    break
                row = self.conn.execute("SELECT stop_requested FROM tasks WHERE id = ?", (task["id"],)).fetchone()
                if row["stop_requested"]:
                    outcome, note = "stopped", f"stop requested; next step: {name}"
                    break
                self.conn.execute("UPDATE tasks SET step = ?, updated = ? WHERE id = ?", (name, db.now(), task["id"]))
                result = fn(run) or {}
                self.conn.execute(
                    "INSERT INTO task_steps (task_id, step, result, finished) VALUES (?, ?, ?, ?)",
                    (task["id"], name, json.dumps(result, ensure_ascii=False), db.now()),
                )
                self.heartbeat()
        except tasks.Interrupted:
            outcome = "interrupted"
            log.info("task %d: step %s interrupted, to be resumed", task["id"], step)
        except tasks.Stopped as e:
            outcome, note = "stopped", str(e)[:1000]
        except Exception as e:  # noqa: BLE001  (the step fails, the worker goes on)
            outcome, note = "failed", f"{step}: {type(e).__name__}"
            log.warning("task %d: step %s failed: %s", task["id"], step, type(e).__name__)
        if k.teardown:
            try:
                k.teardown(run, outcome, step, note)
            except Exception as e:  # noqa: BLE001
                log.warning("task %d: teardown failed: %s", task["id"], type(e).__name__)
        if outcome == "interrupted":
            return outcome
        if outcome == "failed":
            self._finish(task["id"], "failed", error=note)
        else:
            self._finish(task["id"], outcome, note=note)
        if outcome == "stopped":
            log.info("task %d: stopped at %s: %s", task["id"], step, note[:200])
        return outcome

    def _finish(self, task_id: int, state: str, error: str | None = None, note: str = "") -> None:
        self.conn.execute(
            "UPDATE tasks SET state = ?, error = ?, note = ?, stop_requested = 0, worker = NULL, updated = ?"
            " WHERE id = ?",
            (state, error, note, db.now(), task_id),
        )

    def next_artist(self) -> int | None:
        """With the loop on: the smallest queued artist with no open task
        becomes an artist task (the old `artist --all`)."""
        if tasks.setting(self.conn, "loop", "off") != "on":
            return None
        busy = self.conn.execute(
            "SELECT 1 FROM tasks WHERE kind = 'artist' AND state IN ('queued', 'running') LIMIT 1"
        ).fetchone()
        if busy:
            return None
        row = self.conn.execute(
            """SELECT name FROM artists WHERE status = 'queued' AND name NOT IN (
                   SELECT json_extract(args, '$.artist') FROM tasks
                   WHERE kind = 'artist' AND state IN ('queued', 'running', 'stopped', 'failed'))
               ORDER BY size_bytes IS NULL, size_bytes, name LIMIT 1"""
        ).fetchone()
        if row is None:
            return None
        return tasks.enqueue(self.conn, "artist", {"artist": row["name"]}, who="loop")

    def due(self) -> list[int]:
        """Tasks of the schedules whose time came (one per schedule while
        its last one is still open)."""
        out = []
        now = datetime.now(UTC)
        for s in self.conn.execute("SELECT * FROM schedules WHERE enabled = 1").fetchall():
            last = datetime.fromisoformat(s["last_run"]) if s["last_run"] else None
            if last is not None and now - last < timedelta(minutes=s["every_minutes"]):
                continue
            if s["task_kind"] not in tasks.KINDS:
                continue
            open_ = self.conn.execute(
                "SELECT 1 FROM tasks WHERE kind = ? AND state IN ('queued', 'running')", (s["task_kind"],)
            ).fetchone()
            if open_:
                continue
            args = json.loads(s["args"] or "{}")
            out.append(tasks.enqueue(self.conn, s["task_kind"], args, who=f"schedule:{s['name']}"))
            self.conn.execute("UPDATE schedules SET last_run = ? WHERE name = ?", (db.now(), s["name"]))
        return out

    def run_once(self) -> str | None:
        self.heartbeat()
        self.recover()
        self.due()
        self.scan_again()
        task = self.claim()
        if task is None and self.next_artist() is not None:
            task = self.claim()
        if task is None:
            return None
        outcome = self.run_task(task)
        if outcome != "interrupted" and task["kind"] != covers.NEW:
            self.new_covers(task["id"])
        if outcome != "interrupted":
            self.rebuild_records(task)
        return outcome

    def scan_again(self) -> None:
        """A Navidrome scan asked for while one ran, when that is over."""
        if time.monotonic() < self.scan_look:
            return
        self.scan_look = time.monotonic() + SCAN_LOOK_SECONDS
        try:
            navidrome.scan_again(self.conn, self.settings)
        except navidrome.NavidromeError as e:
            log.warning("a Navidrome scan still waits: %s", e)

    def rebuild_records(self, task: sqlite3.Row) -> None:
        """What the library can be made again from follows it, too."""
        try:
            rebuild.queue_after(self.conn, self.settings, task["kind"], who=f"after:{task['id']}")
        except Exception as e:  # noqa: BLE001
            log.warning("task %d: rebuild-save not queued: %s", task["id"], type(e).__name__)

    def new_covers(self, task_id: int) -> None:
        """The Covers page follows the library: what the task changed is
        looked at next. Never a reason for the worker to stop."""
        try:
            covers.queue_new(self.conn, self.settings, who=f"after:{task_id}")
        except Exception as e:  # noqa: BLE001
            log.warning("task %d: covers-new not queued: %s", task_id, type(e).__name__)

    def run_forever(self) -> None:
        signal.signal(signal.SIGTERM, lambda *_: self.stop.set())
        signal.signal(signal.SIGINT, lambda *_: self.stop.set())
        ensure_schedules(self.conn, self.settings)
        log.info("worker %s started", self.name)
        while not self.stop.is_set():
            if self.run_once() is None:
                self.stop.wait(self.settings.worker_poll_seconds)
        self.heartbeat()
        log.info("worker %s stopped", self.name)
