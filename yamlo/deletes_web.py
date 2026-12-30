"""The Deletes page and its API.

Reading and planning are open to the page and to agents (a plan deletes
nothing: it lists what would go). Running a delete is a person's: the
request must carry the forward auth's user header and no token
(`delete-needs-a-person`), and the person's name goes into the row and the
event log.
"""

from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from . import db, deletes, tasks

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


class PlanBody(BaseModel):
    kind: str
    target: str


class RunBody(BaseModel):
    deletes: list[int] = Field(min_length=1)


def refuse(status: int, rule: str, detail: str) -> JSONResponse:
    return JSONResponse({"detail": detail, "rule": rule}, status_code=status)


def register(app: FastAPI, settings, status, who) -> None:
    def conn():
        return db.connect(settings.app_db)

    def person(request: Request) -> str:
        """The signed-in person, or "" for a token or no identity."""
        if getattr(request.state, "who", "").startswith("token:"):
            return ""
        return request.headers.get("x-authentik-username", "")

    def listing(c, state: str | None = None, limit: int = 200) -> list[dict]:
        sql, params = "SELECT * FROM deletes", []
        if state:
            sql += " WHERE state = ?"
            params.append(state)
        rows = c.execute(sql + " ORDER BY id DESC LIMIT ?", (*params, limit)).fetchall()
        return [deletes.view(r) for r in rows]

    @app.get("/deletes", response_class=HTMLResponse, include_in_schema=False)
    def deletes_page(request: Request, task: int | None = None):
        """Newest plan first. ?task=N (the plan a button just queued) waits
        for that plan and points at its card."""
        c = conn()
        try:
            rows = c.execute("SELECT * FROM deletes WHERE state = 'planned' ORDER BY id DESC").fetchall()
            waiting = deletes.runs_waiting(c)
            pending = [deletes.view(r, files=True, limit=200) | {"running": waiting.get(r["id"])} for r in rows]
            history = [d for d in listing(c) if d["state"] != "planned"][:50]
            focus = {"task": task}
            if task is not None:
                state, did = deletes.plan_task(c, task)
                focus |= {"state": state, "delete": did}
                row = deletes.get(c, did) if did else None
                if row is not None and row["state"] != "planned":
                    focus["note"] = deletes.view(row)["summary"] or row["state"]
        finally:
            c.close()
        ctx = {"pending": pending, "history": history, "who": who(request), "kinds": sorted(deletes.KINDS),
               "focus": focus}  # fmt: skip
        return TEMPLATES.TemplateResponse(request, "deletes.html", ctx)

    @app.get("/api/v1/deletes")
    def api_deletes(state: str | None = None, limit: int = 200) -> list[dict]:
        c = conn()
        try:
            return listing(c, state, limit)
        finally:
            c.close()

    @app.get("/api/v1/deletes/{delete_id}")
    def api_delete(delete_id: int):
        c = conn()
        try:
            r = deletes.get(c, delete_id)
            if r is None:
                return refuse(404, "no-such-delete", "no such delete")
            return deletes.view(r, files=True, limit=5000)
        finally:
            c.close()

    @app.post("/api/v1/deletes/plan")
    def api_plan(body: PlanBody, request: Request):
        if body.kind not in deletes.KINDS:
            return refuse(422, "bad-delete-kind", f"one of {', '.join(sorted(deletes.KINDS))}")
        c = conn()
        try:
            args = {"kind": body.kind, "target": body.target}
            return {"task": tasks.enqueue(c, "delete-plan", args, who=who(request))}
        finally:
            c.close()

    @app.post("/api/v1/deletes/run")
    def api_run_ticked(body: RunBody, request: Request):
        """Run several plans, each as its own task. When one of them cannot
        run any more, none is started."""
        name = person(request)
        if not name:
            return refuse(403, "delete-needs-a-person", "a delete runs only from a signed-in person's session")
        c = conn()
        try:
            try:
                return {"tasks": deletes.queue_runs(c, body.deletes, name)}
            except ValueError as e:
                return refuse(409, "not-planned", f"nothing started: {e}")
        finally:
            c.close()

    @app.post("/api/v1/deletes/{delete_id}/run")
    def api_run(delete_id: int, request: Request):
        name = person(request)
        if not name:
            return refuse(403, "delete-needs-a-person", "a delete runs only from a signed-in person's session")
        c = conn()
        try:
            try:
                return {"task": deletes.queue_run(c, delete_id, name)}
            except ValueError as e:
                return refuse(409, "not-planned", str(e))
        finally:
            c.close()

    @app.post("/api/v1/deletes/{delete_id}/cancel")
    def api_cancel(delete_id: int, request: Request):
        c = conn()
        try:
            if not deletes.cancel(c, delete_id, who(request)):
                return refuse(409, "not-planned", "only a planned delete is cancelled")
            return {"cancelled": delete_id}
        finally:
            c.close()
