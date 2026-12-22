"""The Clean-up pages and their API: what can go from the folder of an artist
that waits, before it runs.

  GET  /cleanup, /cleanup/{artist}           the artists; one of them
  GET  /api/v1/cleanup, /api/v1/cleanup/{artist}   the same, as JSON
  POST /api/v1/cleanup {"artist"?}           queue the check: reads only
  POST /api/v1/cleanup/{artist}/plan         {"same", "broken": {folder:
                                             "files" | "folder"}}: queue the
                                             delete's plan

The delete itself is run by a person, on /deletes."""

import json
import os
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from . import cleanup, db, tasks
from .review import Refused

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
WORDS = {
    cleanup.PUBLISHED: "as in its torrent: get another release",
    cleanup.DAMAGED: "differs from its torrent: the same torrent fixes it",
    cleanup.UNKNOWN: "no torrent to compare with",
}


class CheckBody(BaseModel):
    artist: str | None = None


class CleanBody(BaseModel):
    same: bool = False
    broken: dict[str, Literal["files", "folder"]] = {}


def register(app: FastAPI, settings, status, who) -> None:
    def conn():
        return db.connect(settings.app_db)

    def open_checks(c) -> list[dict]:
        return [{"task": t["id"], "state": t["state"], "artist": json.loads(t["args"] or "{}").get("artist", "")}
                for t in c.execute("SELECT id, args, state FROM tasks WHERE kind = ? AND state IN"
                                   " ('queued', 'running') ORDER BY id", (cleanup.KIND,))]  # fmt: skip

    def listing(c) -> dict:
        if not cleanup.configured(settings):
            return {"configured": False, "artists": [], "open": []}
        done = {r["artist"]: r for r in c.execute("SELECT artist, summary, updated FROM cleanups")}
        rows = []
        for a in cleanup.artists(c, settings):
            r = done.get(a["name"])
            rows.append({**a, "summary": json.loads(r["summary"]) if r else None, "updated": r["updated"] if r else ""})
        rows.sort(key=lambda a: (-a["stops"], a["name"].casefold()))
        return {"configured": True, "artists": rows, "open": open_checks(c)}

    def one(c, artist: str) -> dict:
        a = next((x for x in cleanup.artists(c, settings) if x["name"] == artist), None) if (
            cleanup.configured(settings)) else None  # fmt: skip
        if a is None:
            raise Refused("no-such-artist", f"{artist}: no folder that waits", 404)
        r = c.execute("SELECT * FROM cleanups WHERE artist = ?", (artist,)).fetchone()
        return {**a, "open": [t for t in open_checks(c) if t["artist"] in ("", artist)],
                "updated": r["updated"] if r else "", "summary": json.loads(r["summary"]) if r else None,
                "result": json.loads(r["result"]) if r else None}  # fmt: skip

    @app.get("/cleanup", response_class=HTMLResponse, include_in_schema=False)
    def cleanup_page(request: Request):
        c = conn()
        try:
            ctx = listing(c)
        finally:
            c.close()
        return TEMPLATES.TemplateResponse(request, "cleanup.html", ctx)

    @app.get("/cleanup/{artist}", response_class=HTMLResponse, include_in_schema=False)
    def cleanup_artist_page(request: Request, artist: str):
        c = conn()
        try:
            a = one(c, artist)
        finally:
            c.close()
        top = cleanup.artist_dir(settings, artist)
        down = os.path.realpath(str(settings.downloads_dir)) if settings.downloads_dir else top
        r = a["result"] or {"same": [], "broken": [], "torrents": []}
        groups = {}
        for s in r["same"]:
            groups.setdefault(os.path.dirname(os.path.relpath(s["path"], top)) or ".", []).append(
                {"name": os.path.basename(s["path"]), "size": s["size"], "audio": s["audio"],
                 "kept": os.path.relpath(s["kept"]["path"], down)})  # fmt: skip
        return TEMPLATES.TemplateResponse(request, "cleanup_artist.html", {
            "a": a, "r": r, "same": groups, "words": WORDS, "by_key": {t["key"]: t for t in r["torrents"]},
            "base": os.path.basename, "down": down, "rel": os.path.relpath})  # fmt: skip

    @app.get("/api/v1/cleanup")
    def api_list() -> dict:
        """The artists that wait, those with broken files first, each with
        the summary of its last check."""
        c = conn()
        try:
            return listing(c)
        finally:
            c.close()

    @app.get("/api/v1/cleanup/{artist}")
    def api_one(artist: str) -> dict:
        """One artist's check: `same` (files the downloads folder has too),
        `broken` (per folder, with each file's verdict) and `torrents`."""
        c = conn()
        try:
            return one(c, artist)
        finally:
            c.close()

    @app.post("/api/v1/cleanup")
    def api_check(body: CheckBody, request: Request) -> dict:
        """Queue the check of one artist, or of every artist that waits. It
        only reads, but every byte of each likely copy."""
        c = conn()
        try:
            if body.artist:
                one(c, body.artist)
            for t in open_checks(c):
                if t["artist"] == (body.artist or "") or not t["artist"]:
                    return {"task": t["task"]}
            args = {"artist": body.artist} if body.artist else {}
            return {"task": tasks.enqueue(c, cleanup.KIND, args, who=who(request))}
        finally:
            c.close()

    @app.post("/api/v1/cleanup/{artist}/plan")
    def api_plan(artist: str, body: CleanBody, request: Request) -> dict:
        """Plan the delete of what was chosen; a person runs it on /deletes."""
        c = conn()
        try:
            one(c, artist)
            try:
                cleanup.choose(c, artist, body.same, body.broken)
            except ValueError as e:
                raise Refused("bad-choice", str(e), 422) from None
            args = {"kind": cleanup.DELETE, "target": artist}
            return {"task": tasks.enqueue(c, "delete-plan", args, who=who(request))}
        finally:
            c.close()
