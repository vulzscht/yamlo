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
        def fn(run):
            calls.append(name)
            return {}

        return fn

    tasks.kind("probe", [("one", step("one")), ("two", step("two"))])
    dead = Worker(settings, name="dead")
    tid = tasks.enqueue(dead.conn, "probe")
    dead.heartbeat()
    task = dead.claim()
    # the first step ran and was committed, then the pod was killed
    tasks.KINDS["probe"].steps[0][1](tasks.Run(dead.conn, task, {}))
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
    def boom(run):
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

    def keep(run):
        seen.update(run.args)
        return {"n": run.args["n"]}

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


def test_a_stop_is_not_a_failure_and_resumes_at_its_step(settings):
    calls = []

    def one(run):
        calls.append("one")

    def two(run):
        calls.append("two")
        if not run.args.get("ok"):
            raise tasks.Stopped("two: look at this")

    tasks.kind("stops", [("one", one), ("two", two), ("three", lambda run: calls.append("three"))])
    w = Worker(settings, name="w")
    tid = tasks.enqueue(w.conn, "stops", who="alice")
    assert w.run_once() == "stopped"
    t = tasks.get(w.conn, tid)
    assert (t["state"], t["step"], t["note"], t["error"]) == ("stopped", "two", "two: look at this", None)
    assert tasks.resume(w.conn, tid, who="bob", args={"ok": True})
    calls.clear()
    assert w.run_once() == "done"
    assert calls == ["two", "three"]
    kinds = [r["kind"] for r in w.conn.execute("SELECT kind FROM events WHERE task_id = ? ORDER BY id", (tid,))]
    assert kinds == ["queued", "resumed"]


def test_resume_can_skip_the_step_a_person_accepted(settings):
    calls = []

    def a(run):
        raise tasks.Stopped("a")

    tasks.kind("skip", [("a", a), ("b", lambda run: calls.append("b"))])
    w = Worker(settings, name="w")
    tid = tasks.enqueue(w.conn, "skip")
    assert w.run_once() == "stopped"
    assert tasks.resume(w.conn, tid, who="bob", skip="a")
    assert w.run_once() == "done"
    assert calls == ["b"]
    result = w.conn.execute("SELECT result FROM task_steps WHERE task_id = ? AND step = 'a'", (tid,)).fetchone()[0]
    assert json.loads(result)["skipped_by"] == "bob"


def test_stop_request_ends_the_task_between_steps(settings):
    calls = []
    w = Worker(settings, name="w")

    def first(run):
        calls.append("first")
        tasks.request_stop(run.conn, run.id, who="alice")

    tasks.kind("long", [("first", first), ("second", lambda run: calls.append("second"))])
    tid = tasks.enqueue(w.conn, "long")
    assert w.run_once() == "stopped"
    assert calls == ["first"]
    t = tasks.get(w.conn, tid)
    assert t["note"] == "stop requested; next step: second" and t["stop_requested"] == 0


def test_a_queued_task_stops_at_once(settings):
    w = Worker(settings, name="w")
    tid = tasks.enqueue(w.conn, "noop")
    assert tasks.request_stop(w.conn, tid, who="alice")
    assert tasks.get(w.conn, tid)["state"] == "stopped"
    assert w.run_once() is None


def test_setup_and_teardown_see_the_outcome(settings):
    seen = []
    tasks.kind("hooks", [("a", lambda run: run.ctx.update(a=1)), ("b", lambda run: None)],
               setup=lambda run, first: seen.append(("setup", first)),
               teardown=lambda run, outcome, step, note: seen.append((outcome, step, run.ctx.get("a"))))  # fmt: skip
    w = Worker(settings, name="w")
    tasks.enqueue(w.conn, "hooks")
    assert w.run_once() == "done"
    assert seen == [("setup", "a"), ("done", "b", 1)]


def test_a_long_step_interrupted_by_shutdown_runs_again(settings):
    calls = []

    def long(run):
        calls.append(len(calls))
        if run.stopping():
            raise tasks.Interrupted()
        return {"n": len(calls)}

    tasks.kind("long-step", [("only", long)])
    w = Worker(settings, name="w")
    tid = tasks.enqueue(w.conn, "long-step")
    w.stop.set()  # the pod is being stopped while the step runs
    w.heartbeat()
    assert w.run_task(w.claim()) == "interrupted"
    assert tasks.get(w.conn, tid)["state"] == "running" and tasks.done_steps(w.conn, tid) == set()
    w2 = Worker(settings, name="w")  # the same pod name, restarted
    assert w2.run_once() == "done"
    assert tasks.done_steps(w2.conn, tid) == {"only"}
