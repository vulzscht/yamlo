"""Tasks: a kind, its arguments, and ordered steps. Each step's result is
committed before the next starts, so a task that a crash or a restart
interrupted resumes at its first unfinished step.

Phase 0 has one kind, `noop`, which only proves that: two steps, each
recorded."""

import json
import sqlite3
from collections.abc import Callable

from . import db

# kind -> [(step name, function(conn, task, args) -> result dict)]
Step = tuple[str, Callable[[sqlite3.Connection, sqlite3.Row, dict], dict]]
KINDS: dict[str, list[Step]] = {}


def kind(name: str, steps: list[Step]) -> None:
    KINDS[name] = steps


def _noop_step(conn: sqlite3.Connection, task: sqlite3.Row, args: dict) -> dict:
    return {"ok": True}


kind("noop", [("first", _noop_step), ("second", _noop_step)])


def enqueue(conn: sqlite3.Connection, kind_name: str, args: dict | None = None) -> int:
    if kind_name not in KINDS:
        raise ValueError(f"unknown task kind: {kind_name}")
    t = db.now()
    cur = conn.execute(
        "INSERT INTO tasks (kind, args, state, created, updated) VALUES (?, ?, 'queued', ?, ?)",
        (kind_name, json.dumps(args or {}), t, t),
    )
    return int(cur.lastrowid)


def counts(conn: sqlite3.Connection) -> dict[str, int]:
    return {r["state"]: r["n"] for r in conn.execute("SELECT state, COUNT(*) AS n FROM tasks GROUP BY state")}


def done_steps(conn: sqlite3.Connection, task_id: int) -> set[str]:
    return {r["step"] for r in conn.execute("SELECT step FROM task_steps WHERE task_id = ?", (task_id,))}
