"""The Audit pages and their API: where every imported file of an artist is
now (in the library, waiting in review, left in the source, deleted,
MISSING), per source release folder, and what disagrees.

An audit is a task (`audit`): read only, its result kept in app.db. A
person's session or a `write` token may queue one; it runs daily for every
artist too."""

import json
import os
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from . import audit, db, tasks
from .review import Refused

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


# the findings column: missing files show in the places column already
FINDING_WORDS = {
    "card": lambda n: f"{n} review card{'s' if n > 1 else ''} disagree{'' if n > 1 else 's'}",
    "incomplete": lambda n: f"{n} incomplete album{'s' if n > 1 else ''}",
    "check": lambda n: "import check problems",
    "leftovers": lambda n: "leftovers in the source",
}


class AuditBody(BaseModel):
    artist: str | None = None


def register(app: FastAPI, settings, status, who) -> None:
    def conn():
        return db.connect(settings.app_db)

    def listing(c) -> dict:
        rows = []
        for r in c.execute("SELECT artist, summary, updated FROM audits"):
            s = json.loads(r["summary"] or "{}")
            rows.append({"artist": r["artist"], "updated": r["updated"], **s})
        rows.sort(key=lambda r: (audit.rank(r), r["artist"].casefold()))
        have = {r["artist"] for r in rows}
        never = [a for a in audit.artists(settings) if a not in have]
        open_ = c.execute(f"SELECT id, args, state FROM tasks WHERE kind = '{audit.KIND}'"
                          " AND state IN ('queued', 'running') ORDER BY id").fetchall()  # fmt: skip
        tasks_open = [{"task": t["id"], "state": t["state"], **json.loads(t["args"] or "{}")} for t in open_]
        return {"artists": rows, "never": never, "open": tasks_open}

    def one(c, artist: str) -> dict:
        r = c.execute("SELECT * FROM audits WHERE artist = ?", (artist,)).fetchone()
        if r is None:
            if artist not in audit.artists(settings):
                raise Refused("no-such-artist", f"{artist}: no import trail in the work dir", 404)
            return {"artist": artist, "summary": None, "folders": [], "findings": [], "files": []}
        return {"artist": artist, "updated": r["updated"], "version": r["version"],
                "summary": json.loads(r["summary"]), **json.loads(r["trail"])}  # fmt: skip

    @app.get("/audit", response_class=HTMLResponse, include_in_schema=False)
    def audit_page(request: Request):
        c = conn()
        try:
            ctx = listing(c)
        finally:
            c.close()
        words = {"words": audit.WORDS, "finding_words": FINDING_WORDS, "short": audit.SHORT}
        return TEMPLATES.TemplateResponse(request, "audit.html", {**ctx, **words})

    @app.get("/audit/{artist}", response_class=HTMLResponse, include_in_schema=False)
    def audit_artist_page(request: Request, artist: str):
        c = conn()
        try:
            a = one(c, artist)
            cards = {}
            ids = sorted({f["card"] for f in a["files"] if f.get("card")})
            for i in range(0, len(ids), 500):
                chunk = ids[i : i + 500]
                for r in c.execute(f"SELECT id, status FROM albums WHERE id IN ({','.join('?' * len(chunk))})", chunk):
                    cards[r["id"]] = r["status"]
        finally:
            c.close()
        by_folder = {}
        for f in a["files"]:
            by_folder.setdefault(f["folder"], []).append(f)
        return TEMPLATES.TemplateResponse(request, "audit_artist.html", {
            "a": a, "by_folder": by_folder, "words": audit.WORDS, "cards": cards,
            "lib": str(settings.library_dir or ""), "inbox": str(settings.inbox_dir or ""),
            "source": (a["summary"] or {}).get("source", ""), "rel": _rel})  # fmt: skip

    @app.get("/api/v1/audit")
    def api_list() -> dict:
        """Every audited artist's summary, worst first; the artists never
        audited; the audit tasks queued or running."""
        c = conn()
        try:
            return listing(c)
        finally:
            c.close()

    @app.get("/api/v1/audit/{artist}")
    def api_one(artist: str) -> dict:
        """One artist's audit: its summary, findings, folders and every file's place."""
        c = conn()
        try:
            return one(c, artist)
        finally:
            c.close()

    @app.post("/api/v1/audit")
    def api_run(body: AuditBody, request: Request) -> dict:
        """Queue an audit: of one artist, or of every artist (no artist)."""
        c = conn()
        try:
            args = {"artist": body.artist} if body.artist else {}
            if body.artist and body.artist not in audit.artists(settings):
                raise Refused("no-such-artist", f"{body.artist}: no import trail in the work dir", 404)
            for t in c.execute(f"SELECT id, args FROM tasks WHERE kind = '{audit.KIND}'"
                               " AND state IN ('queued', 'running')"):  # fmt: skip
                if json.loads(t["args"] or "{}").get("artist") in (None, body.artist):
                    raise Refused("task-open", f"an audit that covers this is queued already (task {t['id']})")
            return {"task": tasks.enqueue(c, audit.KIND, args, who=who(request))}
        finally:
            c.close()


def _rel(path: str, *roots: str) -> str:
    """A path shown short: under one of the roots, relative to it."""
    for r in roots:
        if r and (path == r or path.startswith(r.rstrip(os.sep) + os.sep)):
            return os.path.relpath(path, r)
    return path
