"""The Play page and its API: folders put in the music server as they are.

  GET  /play[?in=<folder>]     what is there; the folders that can be added
  GET  /api/v1/play            the same, as JSON
  POST /api/v1/play            {"source", "album_artist"?}: queue the task that
                               puts a folder there, or makes its cues anew

Taking one out is a delete (`play-remove`), and so is taking the split copies
of its albums out of the library (`split-copies`, play_over.py): a person
runs it on /deletes."""

import json
import os
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from . import db, play, play_over
from .review import Refused

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
# artist folders worth offering: the others are in the library already
OFFERED = ("queued", "stopped", "failed", "parked")


class PlayBody(BaseModel):
    source: str
    album_artist: str | None = Field(None, max_length=200)


def _subfolders(path: str) -> list[str]:
    try:
        with os.scandir(path) as it:
            return play._dirs([e.name for e in it if e.is_dir(follow_symlinks=False)])
    except OSError:
        return []


def register(app: FastAPI, settings, status, who) -> None:
    def conn():
        return db.connect(settings.app_db)

    def listing(c, inside: str = "") -> dict:
        if not play.configured(settings):
            return {"configured": False, "there": [], "folders": [], "open": [], "in": "", "up": None}
        rows, state = [], {}
        for r in c.execute("SELECT * FROM plays ORDER BY updated DESC"):
            state[r["name"]] = r["state"]
            if r["state"] == "there":
                rows.append({"name": r["name"], "source": r["source"], "updated": r["updated"],
                             "album_artist": r["album_artist"],
                             **json.loads(r["summary"] or "{}")})  # fmt: skip
        root = os.path.realpath(str(settings.music_root))
        found, up = [], None
        if inside:
            try:
                path, _ = play.place(settings, inside)
            except play.Refused as e:
                raise Refused("bad-folder", str(e), 404) from None
            found = [os.path.join(path, d) for d in _subfolders(path)]
            try:
                play.place(settings, os.path.dirname(path))
                up = os.path.relpath(os.path.dirname(path), root)
            except play.Refused:
                up = ""
        else:
            if settings.downloads_dir:
                top = os.path.realpath(str(settings.downloads_dir))
                found = [os.path.join(top, d) for d in _subfolders(top)]
            for r in c.execute("SELECT name, status FROM artists ORDER BY name"):
                if r["status"].split(":")[0] in OFFERED and os.path.isdir(os.path.join(root, r["name"])):
                    found.append(os.path.join(root, r["name"]))
        folders = []
        for p in found:
            try:
                _, name = play.place(settings, p)
            except play.Refused:
                continue
            parts = name.split(os.sep)
            there = any(state.get(os.sep.join(parts[: i + 1])) == "there" for i in range(len(parts)))
            folders.append({"source": os.path.relpath(p, root), "label": os.path.basename(p), "there": there,
                            "more": bool(_subfolders(p))})  # fmt: skip
        open_ = [{"task": t["id"], "state": t["state"], "source": json.loads(t["args"] or "{}").get("source", "")}
                 for t in c.execute("SELECT id, args, state FROM tasks WHERE kind = ? AND state IN"
                                    " ('queued', 'running') ORDER BY id", (play.KIND,))]  # fmt: skip
        return {"configured": True, "there": rows, "folders": folders, "open": open_, "in": inside, "up": up}

    @app.get("/play", response_class=HTMLResponse, include_in_schema=False)
    def play_page(request: Request):
        c = conn()
        try:
            ctx = listing(c, request.query_params.get("in", ""))
        finally:
            c.close()
        return TEMPLATES.TemplateResponse(
            request, "play.html", {**ctx, "inside": ctx["in"], "marker": play.MARKER, "over": play_over.KIND}
        )

    @app.get("/api/v1/play")
    def api_list(inside: str = "") -> dict:
        """The folders in the play folder, and those that can be added
        (`inside`: the folders under that one, as a path under the music root)."""
        c = conn()
        try:
            return listing(c, inside)
        finally:
            c.close()

    @app.post("/api/v1/play")
    def api_put(body: PlayBody, request: Request) -> dict:
        """Put a folder in the music server as it is: hard links, clean cue
        sheets, a cover. Nothing is written into the folder. `album_artist`:
        one name for all its disc images; "" for as credited; left out, the
        folder keeps what it has."""
        c = conn()
        try:
            return {"task": play.queue(c, settings, body.source, who(request), body.album_artist)}
        except play.Refused as e:
            raise Refused("bad-folder", str(e), 422) from None
        finally:
            c.close()
