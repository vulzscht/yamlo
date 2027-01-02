"""The Disc images page and its API (swaps.py): split albums of the library
whose disc image lies in the downloads.

  GET  /swaps                   the page
  GET  /api/v1/swaps            the same, as JSON
  POST /api/v1/swaps/look       look through the downloads now
  POST /api/v1/swaps/plan       {"albums": [id, ...]}: a delete plan for each

Nothing changes here: each plan waits on /deletes, where a person runs it."""

import json
from contextlib import closing
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from . import bring, db, swaps, tasks
from .review import Refused

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


class PlanBody(BaseModel):
    albums: list[int] = Field(min_length=1, max_length=5000)


def register(app: FastAPI, settings, status, who) -> None:
    def conn():
        return closing(db.connect(settings.app_db))

    def open_look(c) -> int | None:
        t = c.execute("SELECT id FROM tasks WHERE kind = ? AND state IN ('queued', 'running')", (swaps.LOOK,))
        t = t.fetchone()
        return t["id"] if t else None

    def data(c) -> dict:
        last = c.execute("SELECT id, state, note, error, updated FROM tasks WHERE kind = ?"
                         " ORDER BY id DESC LIMIT 1", (swaps.LOOK,)).fetchone()  # fmt: skip
        said, trouble = {}, ""
        if last and last["state"] == "done":
            r = c.execute("SELECT result FROM task_steps WHERE task_id = ?", (last["id"],)).fetchone()
            said = json.loads(r["result"] or "{}") if r else {}
        elif last and last["state"] in ("stopped", "failed"):
            trouble = last["note"] or last["error"] or last["state"]
        return {"configured": bring.configured(settings), "looking": open_look(c), "trouble": trouble,
                "looked": last["updated"] if last else "", "images": said.get("images"),
                "left_out": said.get("left_out") or {}, "albums": swaps.listing(c)}  # fmt: skip

    @app.get("/swaps", response_class=HTMLResponse, include_in_schema=False)
    def swaps_page(request: Request):
        with conn() as c:
            return TEMPLATES.TemplateResponse(request, "swaps.html", {"d": data(c)})

    @app.get("/api/v1/swaps")
    def api_swaps() -> dict:
        """The albums of the last look. `same`: "sound" (every track is the
        image's to the bit) or "number" (another rip of the same CD).
        `delete`: its open plan."""
        with conn() as c:
            return data(c)

    @app.post("/api/v1/swaps/look")
    def api_look(request: Request) -> dict:
        """Queue a look through the downloads; it reads only."""
        if not bring.configured(settings):
            raise Refused("not-configured", "no music root, work dir or downloads folder", 409)
        with conn() as c:
            return {"task": open_look(c) or tasks.enqueue(c, swaps.LOOK, who=who(request))}

    @app.post("/api/v1/swaps/plan")
    def api_plan(body: PlanBody, request: Request) -> dict:
        """A delete plan for each of these albums. Running one, which only a
        signed-in person can, puts the image in first and then deletes the
        tracks."""
        with conn() as c:
            try:
                return {"tasks": swaps.queue_plans(c, body.albums, who(request))}
            except ValueError as e:
                raise Refused("not-in-the-list", str(e), 404) from None
