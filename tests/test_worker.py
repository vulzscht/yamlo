import json
import signal

import pytest

from yamlo import db, tasks
from yamlo.worker import Worker


def test_runs_a_task(settings):
    w = Worker(settings, name="w1")
    tid = tasks.enqueue(w.conn, "noop")
    assert w.run_once() == "done"
    row = w.conn.execute("SELECT state, worker FROM tasks WHERE id = ?", (tid,)).fetchone()
    assert (row["state"], row["worker"]) == ("done", None)
    assert tasks.done_steps(w.conn, tid) == {"first", "second"}
    assert w.run_once() is None


def test_resumes_after_a_crash(settings):
    """A worker dies after the first step: the next one starts at the second."""
    calls = []

    def step(name):
        def fn(conn, task, args):
            calls.append(name)
            return {}

        return fn

    tasks.kind("probe", [("one", step("one")), ("two", step("two"))])
    dead = Worker(settings, name="dead")
    tid = tasks.enqueue(dead.conn, "probe")
    dead.heartbeat()
    task = dead.claim()
    # the first step ran and was committed, then the pod was killed
    tasks.KINDS["probe"][0][1](dead.conn, task, {})
    dead.conn.execute(
        "INSERT INTO task_steps (task_id, step, result, finished) VALUES (?, 'one', '{}', ?)", (tid, db.now())
    )
    # its heartbeat goes stale
    dead.conn.execute("UPDATE workers SET seen = '2000-01-01T00:00:00+00:00' WHERE name = 'dead'")
    calls.clear()

    alive = Worker(settings, name="alive")
    assert alive.run_once() == "done"
    assert calls == ["two"]


def test_a_live_workers_task_is_left_alone(settings):
    busy = Worker(settings, name="busy")
    tasks.enqueue(busy.conn, "noop")
    busy.heartbeat()
    busy.claim()
    other = Worker(settings, name="other")
    assert other.run_once() is None  # nothing queued, and busy's task is not taken


def test_failed_step_names_only_the_type(settings):
    def boom(conn, task, args):
        raise RuntimeError("secret value in the message")

    tasks.kind("boom", [("only", boom)])
    w = Worker(settings, name="w")
    tid = tasks.enqueue(w.conn, "boom")
    assert w.run_once() == "failed"
    error = w.conn.execute("SELECT error FROM tasks WHERE id = ?", (tid,)).fetchone()[0]
    assert error == "only: RuntimeError"


def test_unknown_kind_is_refused(settings):
    w = Worker(settings, name="w")
    with pytest.raises(ValueError):
        tasks.enqueue(w.conn, "no-such-kind")


def test_args_round_trip(settings):
    seen = {}

    def keep(conn, task, args):
        seen.update(args)
        return {"n": args["n"]}

    tasks.kind("keep", [("k", keep)])
    w = Worker(settings, name="w")
    tid = tasks.enqueue(w.conn, "keep", {"n": 7})
    w.run_once()
    assert seen == {"n": 7}
    result = w.conn.execute("SELECT result FROM task_steps WHERE task_id = ?", (tid,)).fetchone()[0]
    assert json.loads(result) == {"n": 7}


def test_sigterm_handler(settings, monkeypatch):
    """run_forever installs a SIGTERM handler that sets the stop flag (a
    container's PID 1 must handle SIGTERM, or the pod waits for SIGKILL)."""
    installed = {}
    monkeypatch.setattr(signal, "signal", lambda sig, fn: installed.__setitem__(sig, fn))
    w = Worker(settings, name="w")
    w.stop.set()  # return at once
    w.run_forever()
    installed[signal.SIGTERM](signal.SIGTERM, None)
    assert w.stop.is_set()
