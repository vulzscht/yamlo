"""The worker: takes queued tasks one at a time and runs their steps.

- A heartbeat row says it is alive. A task left `running` by a worker whose
  heartbeat went stale (a crash, a killed pod) goes back to `queued`, and
  its next run starts at its first unfinished step.
- SIGTERM ends the worker after the current step: the step is committed,
  the task stays `running` with this worker's name, and the next worker
  takes it over once the heartbeat is stale, or at once on its own start
  when the name is its own.
"""

import json
import logging
import signal
import socket
import sqlite3
import threading
from datetime import UTC, datetime, timedelta

from . import db, tasks
from .settings import Settings

log = logging.getLogger("yamlo.worker")


class Worker:
    def __init__(self, settings: Settings, name: str | None = None):
        self.settings = settings
        self.name = name or socket.gethostname()
        self.stop = threading.Event()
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
        steps = tasks.KINDS.get(task["kind"])
        if steps is None:
            self._finish(task["id"], "failed", error=f"unknown task kind: {task['kind']}")
            return "failed"
        args = json.loads(task["args"] or "{}")
        done = tasks.done_steps(self.conn, task["id"])
        for name, fn in steps:
            if name in done:
                continue
            if self.stop.is_set():
                log.info("task %d: stopping before step %s", task["id"], name)
                return "interrupted"
            self.conn.execute("UPDATE tasks SET step = ?, updated = ? WHERE id = ?", (name, db.now(), task["id"]))
            try:
                result = fn(self.conn, task, args)
            except Exception as e:  # noqa: BLE001  (the step fails, the worker goes on)
                self._finish(task["id"], "failed", error=f"{name}: {type(e).__name__}")
                log.warning("task %d: step %s failed: %s", task["id"], name, type(e).__name__)
                return "failed"
            self.conn.execute(
                "INSERT INTO task_steps (task_id, step, result, finished) VALUES (?, ?, ?, ?)",
                (task["id"], name, json.dumps(result), db.now()),
            )
            self.heartbeat()
        self._finish(task["id"], "done")
        return "done"

    def _finish(self, task_id: int, state: str, error: str | None = None) -> None:
        self.conn.execute(
            "UPDATE tasks SET state = ?, error = ?, worker = NULL, updated = ? WHERE id = ?",
            (state, error, db.now(), task_id),
        )

    def run_once(self) -> str | None:
        self.heartbeat()
        self.recover()
        task = self.claim()
        if task is None:
            return None
        return self.run_task(task)

    def run_forever(self) -> None:
        signal.signal(signal.SIGTERM, lambda *_: self.stop.set())
        signal.signal(signal.SIGINT, lambda *_: self.stop.set())
        log.info("worker %s started", self.name)
        while not self.stop.is_set():
            if self.run_once() is None:
                self.stop.wait(self.settings.worker_poll_seconds)
        self.heartbeat()
        log.info("worker %s stopped", self.name)
