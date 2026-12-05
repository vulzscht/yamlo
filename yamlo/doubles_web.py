"""The Doubles page and its API.

Reading, planning, comparing and deciding are open to the page and to agents (a write
token may decide: a decision moves nothing). A decision carries the row's
`version` back as `If-Match` (409 `version-changed` otherwise), like a
review card. Moving a dropped copy into the quarantine is a planned delete
(`doubles-quarantine`) that a person runs on /deletes (rule 5).
"""

import json
from pathlib import Path

from fastapi import FastAPI, Header, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from . import compare, db, doubles, spectrum, tasks
from .review import Refused
from .review_web import idempotent, if_match

IMG_HEADERS = {"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"}
TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


class DecisionBody(BaseModel):
    """keep: the ids of the copies that stay ("album:12", "card:..."), or
    "all"."""

    keep: list[str] | str
    note: str = ""


class CompareBody(BaseModel):
    """One row (`row`), or every open row not compared yet; `again` compares
    rows already compared too."""

    row: int | None = None
    again: bool = False


class PlanBody(BaseModel):
    """The whole library, or the releases touching one artist folder; an
    optional Navidrome annotations TSV."""

    artist: str | None = None
    annotations: str | None = None


def listing(conn, state: str | None = None, source: str | None = None, limit: int = 200) -> list[dict]:
    sql, params, where = "SELECT * FROM doubles", [], []
    if state:
        where.append("state = ?")
        params.append(state)
    if source:
        where.append("source = ?")
        params.append(source)
    if where:
        sql += " WHERE " + " AND ".join(where)
    rows = conn.execute(sql + " ORDER BY id LIMIT ?", (*params, limit)).fetchall()
    return [doubles.view(r, full=False) for r in rows]


def counts(conn) -> dict[str, int]:
    have = {r["state"]: r["n"] for r in conn.execute("SELECT state, COUNT(*) AS n FROM doubles GROUP BY state")}
    return {s: have.get(s, 0) for s in doubles.STATES}


def register(app: FastAPI, settings, status, who) -> None:
    def conn():
        return db.connect(settings.app_db)

    def read(c, row_id: int):
        r = doubles.get(c, row_id)
        if r is None:
            raise Refused("no-such-double", f"no double {row_id}", 404)
        return r

    @app.get("/doubles", response_class=HTMLResponse, include_in_schema=False)
    def doubles_page(request: Request, state: str = "open", source: str | None = None):
        state = state if state in doubles.STATES else "open"
        c = conn()
        try:
            ctx = {"rows": listing(c, state, source, 300), "counts": counts(c), "state": state, "source": source,
                   "who": who(request)}  # fmt: skip
        finally:
            c.close()
        return TEMPLATES.TemplateResponse(request, "doubles.html", ctx)

    @app.get("/api/v1/doubles")
    def api_doubles(state: str | None = None, source: str | None = None, limit: int = 500) -> list[dict]:
        """The doubles (one per release and source), without their hashes."""
        c = conn()
        try:
            return listing(c, state, source, limit)
        finally:
            c.close()

    @app.get("/api/v1/doubles/{row_id}")
    def api_double(row_id: int) -> dict:
        """One double: every copy side by side, with their audio hashes."""
        c = conn()
        try:
            return doubles.view(read(c, row_id))
        finally:
            c.close()

    @app.put("/api/v1/doubles/{row_id}/decision")
    def api_decision(row_id: int, body: DecisionBody, request: Request, dry_run: bool = False,
                     if_match_: str | None = Header(None, alias="If-Match")) -> dict:  # fmt: skip
        """Keep these copies (or "all"); the others are dropped. Needs
        If-Match: <version>. Keeping a refused candidate queues its import
        (the doubles guard off); a dropped album waits for its quarantine,
        which a person runs."""
        version = if_match(if_match_)
        if isinstance(body.keep, str) and body.keep != "all":
            raise Refused("bad-decision", 'keep is a list of copy ids, or "all"', 422)
        c = conn()
        try:
            return doubles.decide(c, row_id, version, body.keep, who(request), body.note, dry_run)
        finally:
            c.close()

    @app.post("/api/v1/doubles/plan")
    def api_plan(request: Request, body: PlanBody | None = None, idempotency_key: str | None = Header(None)) -> dict:
        """A doubles-plan task: the releases on 2+ albums and the refused
        picks, into the doubles table. It moves nothing."""
        body = body or PlanBody()
        args = {k: v for k, v in (("artist", body.artist), ("annotations", body.annotations)) if v}
        c = conn()
        name = who(request)
        try:
            return idempotent(c, idempotency_key, f"POST /doubles/plan {body.artist or '*'}",
                              lambda: (tasks.enqueue(c, "doubles-plan", args, who=name), name))  # fmt: skip
        finally:
            c.close()

    @app.get("/api/v1/doubles/{row_id}/spectrum")
    def api_spectrum(row_id: int, copy: str, track: int = 1) -> Response:
        """One track's spectrogram (PNG) of one copy: time across, 0 Hz to
        Nyquist up, a red line at the low-pass the comparison found in it.
        Tracks count from 1 in disc and track order."""
        c = conn()
        try:
            row = read(c, row_id)
        finally:
            c.close()
        d = next((x for x in json.loads(row["copies"] or "[]") if x.get("id") == copy), None)
        if d is None:
            raise Refused("no-such-copy", f"double {row_id} has no copy {copy}", 404)
        paths = compare.track_paths(doubles.open_library(settings), d)
        if not 1 <= track <= len(paths):
            raise Refused("no-such-track", f"{copy} has {len(paths)} tracks", 404)
        cuts = ((d.get("checks") or {}).get("audio") or {}).get("track_cutoffs") or []
        cutoff = cuts[track - 1] if track - 1 < len(cuts) else None
        try:
            data = spectrum.render(paths[track - 1], f"{copy}  track {track} of {len(paths)}", cutoff)
        except Exception:  # noqa: BLE001 -- ffmpeg's or Pillow's failure on one file
            raise Refused("unreadable", "the track cannot be drawn", 415) from None
        return Response(data, media_type="image/png", headers=IMG_HEADERS)

    @app.post("/api/v1/doubles/compare")
    def api_compare(request: Request, body: CompareBody | None = None,
                    idempotency_key: str | None = Header(None)) -> dict:  # fmt: skip
        """A doubles-compare task: each copy's origin, rip log, decode,
        spectrum and dynamics, its audio against the suggested copy's, and
        the better copy. It reads audio only."""
        body = body or CompareBody()
        args = {k: v for k, v in (("row", body.row), ("again", body.again)) if v not in (None, False)}
        c = conn()
        name = who(request)
        try:
            if body.row is not None:
                read(c, body.row)
            return idempotent(c, idempotency_key, f"POST /doubles/compare {body.row if body.row is not None else '*'}",
                              lambda: (tasks.enqueue(c, "doubles-compare", args, who=name), name))  # fmt: skip
        finally:
            c.close()

    @app.post("/api/v1/doubles/{row_id}/quarantine")
    def api_quarantine(row_id: int, request: Request) -> dict:
        """Plan the quarantine of the copies that go (a decision's, or the
        identical and upgrade copies of a ready row): a delete-plan task. The
        plan shows on /deletes; a person runs it."""
        c = conn()
        try:
            r = read(c, row_id)
            if r["state"] not in ("decided", "ready"):
                raise Refused("nothing-to-move", f"the double is {r['state']}: only a decided or ready one moves")
            args = {"kind": "doubles-quarantine", "target": str(row_id)}
            return {"task": tasks.enqueue(c, "delete-plan", args, who=who(request)), "deletes": "/deletes"}
        finally:
            c.close()
