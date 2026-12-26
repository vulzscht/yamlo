"""The Skipped files page: the spare copies beside a sound FLAC, those left
where they are and never imported, and those the import removed.

  GET  /skipped[?artist=]           by artist: the file, the FLAC that is
                                    better, why, its size
  GET  /api/v1/skipped[?artist=]    the same, as JSON
  POST /api/v1/skipped/unmark {"path"}   a marked file counts again (a task)"""

import json
import os
from pathlib import Path

from fastapi import FastAPI, Header, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from . import db, spares, tasks
from .review import Refused
from .review_web import idempotent

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


class UnmarkBody(BaseModel):
    path: str


def register(app: FastAPI, settings, status, who) -> None:
    root = str(settings.music_root or "")

    def conn():
        return db.connect(settings.app_db)

    def short(path: str) -> str:
        return os.path.relpath(path, root) if root and path.startswith(root + os.sep) else path

    def waiting(c) -> dict[str, int]:
        rows = c.execute(
            "SELECT id, args FROM tasks WHERE kind = ? AND state IN ('queued', 'running')", (spares.UNSKIP,)
        )
        return {json.loads(r["args"]).get("path", ""): r["id"] for r in rows}

    def listing(c, artist: str | None = None) -> dict:
        busy = waiting(c)
        rows = [{**r, "file": short(r["was"] or r["path"]), "better_file": short(r["better"]),
                 "task": busy.get(r["path"])} for r in spares.rows(c, artist)]  # fmt: skip
        by: dict[str, dict] = {}
        for r in rows:
            a = by.setdefault(r["artist"], {"artist": r["artist"], "marked": [], "removed": []})
            a[r["state"]].append(r)
        out = {"artists": sorted(by.values(), key=lambda a: a["artist"].casefold())}
        for state in (spares.MARKED, spares.REMOVED):
            mine = [r for r in rows if r["state"] == state]
            out[state] = {"files": len(mine), "bytes": sum(r["size"] for r in mine)}
        return out

    @app.get("/skipped", response_class=HTMLResponse, include_in_schema=False)
    def skipped_page(request: Request, artist: str | None = None):
        c = conn()
        try:
            ctx = {"s": listing(c, artist or None), "artist": artist or "", "who": who(request)}
        finally:
            c.close()
        return TEMPLATES.TemplateResponse(request, "skipped.html", ctx)

    @app.get("/api/v1/skipped")
    def api_skipped(artist: str | None = None) -> dict:
        """`marked`: left where it is and out of every import and scan;
        `removed`: gone with the import. Each with `better`, the FLAC beside it."""
        c = conn()
        try:
            return listing(c, artist)
        finally:
            c.close()

    @app.post("/api/v1/skipped/unmark")
    def api_unmark(body: UnmarkBody, request: Request, idempotency_key: str | None = Header(None)) -> dict:
        """The file is imported and scanned as any other again."""
        c = conn()
        try:
            if spares.state_of(c, body.path) != spares.MARKED:
                raise Refused("not-marked", "that file is not marked", 404)

            def create():
                t = waiting(c).get(body.path)
                return t or tasks.enqueue(c, spares.UNSKIP, {"path": body.path}, who=who(request)), who(request)

            return idempotent(c, idempotency_key, f"POST /skipped/unmark {body.path}", create)
        finally:
            c.close()
