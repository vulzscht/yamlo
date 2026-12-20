"""The Covers page and its API.

Odd covers come first (no cover, far from square, over 20 MB, one image on
albums of other titles, no Cover Art Archive front). A choice is applied by
a task (`cover-apply`): a person's session or a `write` token may apply one,
since nothing is deleted (the old cover is kept in `artwork/`). A write
sends the row's `version` as If-Match and gets 409 (`version-changed`) when
the row changed since it was read.

Images: `/api/v1/covers/{id}/image/{path}` serves an image under the album's
folder and nothing else (its real path must stay inside the folder's real
path), as it is or as a thumbnail (`size`), or cropped to a sleeve's front
panel (`crop=left|right`). `/api/v1/covers/{id}/caa/{release|group}` passes
the Cover Art Archive's thumbnail of the album's front through.
"""

import contextlib
import functools
import hashlib
import io
import json
import os
import tempfile
import threading
from pathlib import Path

from fastapi import FastAPI, Header, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from . import covers, db, tasks, thumbs
from .net import COVERARTARCHIVE, NetError
from .review import UUID, Refused
from .review_web import IMAGE_TYPES, idempotent
from .text import ext_of

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

PAGE = 40
STATES = ("odd", "ok", "applied", "kept", "partial", "gone")
IMG_HEADERS = {"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"}


class ChoiceBody(BaseModel):
    """kind: local | crop (path in the album's folder; side left|right, or
    box [x0, y0, x1, y1] a square in the image's pixels; turn 90|180|270
    degrees clockwise first, for a scan made on its side) | join (paths: two
    images that overlap; box on the joined image) | caa-release |
    caa-group | web (url: one the album's lookup found) | url (url) | clear |
    keep."""

    kind: str
    path: str | None = None
    side: str | None = None
    box: list[int] | None = None
    turn: int | None = None
    paths: list[str] | None = None
    url: str | None = None


class ScanBody(BaseModel):
    caa: bool = False


class BulkItem(BaseModel):
    album_id: int
    version: int
    path: str


class BulkBody(BaseModel):
    """The plan's rows a person kept ticked, as GET /api/v1/covers/bulk gave them."""

    items: list[BulkItem]


def if_match(value: str | None) -> int:
    if value is None:
        raise Refused("if-match-required", "send If-Match with the row's version", 428)
    v = value.strip().removeprefix("W/").strip('"')
    if not v.isdigit():
        raise Refused("if-match-required", "If-Match is not a version", 400)
    return int(v)


def view(r, full: bool = False) -> dict:
    cands = json.loads(r["candidates"] or "[]")
    cur = dict(cands[0]) if cands else {}
    d = {"album_id": r["album_id"], "path": r["path"], "state": r["state"], "version": r["version"],
         "updated": r["updated"], "problems": json.loads(r["problems"] or "[]"), "current": cur,
         "decision": json.loads(r["decision"] or "{}")}  # fmt: skip
    if full:
        d["candidates"] = cands[1:]
    else:
        d["candidates_count"] = max(0, len(cands) - 1)
    return d


def where(state: str | None, problem: str | None, q: str = "") -> tuple[str, list]:
    w, p = [], []
    if state:
        sts = [s.strip() for s in state.split(",") if s.strip()]
        bad = [s for s in sts if s not in STATES]
        if bad:
            raise Refused("bad-filter", f"state is one of {', '.join(STATES)}", 422)
        w.append(f"state IN ({','.join('?' * len(sts))})")
        p += sts
    if problem:
        if problem not in covers.PROBLEMS:
            raise Refused("bad-filter", f"problem is one of {', '.join(covers.PROBLEMS)}", 422)
        w.append("EXISTS (SELECT 1 FROM json_each(covers.problems) j WHERE json_extract(j.value, '$.code') = ?)")
        p.append(problem)
    q = (q or "").strip()
    if q:
        # the album id, or words found (any case, any script) in the artist, the title or the folder
        words = q.casefold().split()
        if q.isdigit():
            w.append("album_id = ?")
            p.append(int(q))
        else:
            for word in words:
                w.append("instr(cf(coalesce(json_extract(candidates, '$[0].albumartist'), '') || ' ' ||"
                         " coalesce(json_extract(candidates, '$[0].album'), '') || ' ' || path), ?) > 0")  # fmt: skip
                p.append(word)
    return (" WHERE " + " AND ".join(w)) if w else "", p


# odd ones first, the most problems first, then by album id
ORDER = " ORDER BY state != 'odd', state = 'gone', json_array_length(problems) DESC, album_id"


# Decoding a scan takes about 4 bytes a pixel, and a page asks for hundreds of
# thumbnails at once (the server runs them in parallel threads): the pixels
# being decoded at one time are held to a budget; a scan bigger than the
# budget waits until it is alone. Thumbnails are cached in the (throwaway)
# /tmp, by the file's path, size and mtime.
PIXEL_BUDGET = 16_000_000
_budget = threading.Condition()
_in_flight = [0]


@contextlib.contextmanager
def decoding(pixels: int):
    with _budget:
        _budget.wait_for(lambda: _in_flight[0] == 0 or _in_flight[0] + pixels <= PIXEL_BUDGET)
        _in_flight[0] += pixels
    try:
        yield
    finally:
        with _budget:
            _in_flight[0] -= pixels
            _budget.notify_all()


JOIN_PX = 6_000_000  # what a join's preview holds decoded: the search's levels and two scaled parts


@functools.lru_cache(maxsize=64)
def _join_plan(a: str, b: str, stamp: tuple) -> dict:
    from . import join

    return join.plan(a, b)


def join_plan(a: str, b: str) -> dict:
    """join.plan, kept while neither file changes."""
    sa, sb = os.stat(a), os.stat(b)
    return _join_plan(a, b, (sa.st_size, sa.st_mtime_ns, sb.st_size, sb.st_mtime_ns))


def thumb_cache(path: str, size: int | None, side: str | None, turn: int = 0) -> str:
    st = os.stat(path)
    raw = f"{path}\0{st.st_size}\0{st.st_mtime_ns}\0{size}\0{side}" + (f"\0{turn}" if turn else "")
    d = os.path.join(tempfile.gettempdir(), "yamlo-thumbs")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, hashlib.sha1(raw.encode("utf-8", "surrogateescape")).hexdigest() + ".jpg")


def thumb(data_or_path, size: int | None, side: str | None, turn: int = 0) -> bytes:
    """A JPEG thumbnail (thumbs.render), from the cache when it is there; a
    big non-JPEG is rendered in a capped child (thumbs.TooBig when it does
    not fit)."""
    from PIL import Image

    if not isinstance(data_or_path, str):
        with Image.open(io.BytesIO(data_or_path) if isinstance(data_or_path, bytes) else data_or_path) as im:
            px = im.size[0] * im.size[1]
        with decoding(px):
            return thumbs.render(data_or_path, size, side, turn)
    cached = thumb_cache(data_or_path, size, side, turn)
    if os.path.exists(cached):
        with open(cached, "rb") as fh:
            return fh.read()
    child, px = thumbs.needs_child(data_or_path, size)
    with decoding(px):
        data = (thumbs.in_child if child else thumbs.render)(data_or_path, size, side, turn)
    tmp = f"{cached}.{os.getpid()}.{threading.get_ident()}.part"
    with open(tmp, "wb") as fh:
        fh.write(data)
    os.replace(tmp, cached)
    return data


def register(app: FastAPI, settings, status, who) -> None:
    caa_client = []  # one client for the app: its rate limit holds across requests

    def conn():
        return db.connect(settings.app_db)

    def row_of(c, aid: int):
        r = c.execute("SELECT * FROM covers WHERE album_id = ?", (aid,)).fetchone()
        if r is None:
            raise Refused("no-such-album", f"no cover row for album {aid}: scan first", 404)
        return r

    def listing(c, state, problem, limit, offset, q: str = "") -> dict:
        c.create_function("cf", 1, lambda s: (s or "").casefold(), deterministic=True)
        w, p = where(state, problem, q)
        limit = min(max(limit, 1), 1000)
        rows = c.execute(f"SELECT * FROM covers{w}{ORDER} LIMIT ? OFFSET ?", (*p, limit, max(offset, 0))).fetchall()
        total = c.execute(f"SELECT COUNT(*) FROM covers{w}", p).fetchone()[0]
        counts = {r["state"]: r["n"] for r in c.execute("SELECT state, COUNT(*) AS n FROM covers GROUP BY state")}
        by_problem = {r["code"]: r["n"] for r in c.execute(
            "SELECT json_extract(j.value, '$.code') AS code, COUNT(*) AS n FROM covers, json_each(covers.problems) j"
            " WHERE covers.state = 'odd' GROUP BY code")}  # fmt: skip
        return {"total": total, "limit": limit, "offset": max(offset, 0), "counts": counts, "problems": by_problem,
                "covers": [view(r, full=True) for r in rows]}  # fmt: skip

    @app.get("/covers", response_class=HTMLResponse, include_in_schema=False)
    def covers_page(request: Request, state: str | None = None, problem: str | None = None, page: int = 1,
                    q: str = ""):  # fmt: skip
        q = q.strip()
        if state is None:
            state = "" if q else "odd"  # a search looks through every state
        state = state if state in STATES else None
        problem = problem if problem in covers.PROBLEMS else None
        page = max(page, 1)
        c = conn()
        try:
            data = listing(c, state, problem, PAGE, (page - 1) * PAGE, q)
            scan = c.execute(
                f"SELECT id, state, updated FROM tasks WHERE kind = '{covers.SCAN}' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            busy = {r["aid"]: r["state"] for r in c.execute(
                f"SELECT json_extract(args, '$.album_id') AS aid, state FROM tasks WHERE kind = '{covers.APPLY}'"
                " AND state IN ('queued', 'running')")}  # fmt: skip
        finally:
            c.close()
        pages = max(1, -(-data["total"] // PAGE))
        ctx = {"d": data, "state": state, "problem": problem, "q": q, "page": min(page, pages), "pages": pages,
               "states": STATES, "problem_names": covers.PROBLEMS, "who": who(request), "busy": busy,
               "box_min": covers.BOX_MIN, "box_ratio": covers.BOX_RATIO, "max_px": covers.MAX_PX,
               "scan": dict(scan) if scan else None}  # fmt: skip
        return TEMPLATES.TemplateResponse(request, "covers.html", ctx)

    @app.get("/api/v1/covers")
    def api_covers(problem: str | None = None, state: str | None = None, limit: int = 100, offset: int = 0,
                   q: str = "") -> dict:  # fmt: skip
        """Albums' covers, odd ones first; counts by state and by problem. q: an
        album id, or words that are all in the artist, title or folder."""
        c = conn()
        try:
            return listing(c, state, problem, limit, offset, q)
        finally:
            c.close()

    def person(request: Request) -> str:
        """The signed-in person, or "" for a token or no identity."""
        if getattr(request.state, "who", "").startswith("token:"):
            return ""
        return request.headers.get("x-authentik-username", "")

    @app.get("/covers/bulk", response_class=HTMLResponse, include_in_schema=False)
    def covers_bulk_page(request: Request):
        c = conn()
        try:
            plan = covers.bulk_plan(c)
        finally:
            c.close()
        ctx = {"plan": plan, "who": who(request), "min_px": covers.BULK_MIN_PX, "max_px": covers.MAX_PX}
        return TEMPLATES.TemplateResponse(request, "covers_bulk.html", ctx)

    @app.get("/api/v1/covers/applies")
    def api_applies(hours: int = 24) -> dict:
        """Cover applies queued or running, and those ended in the last hours."""
        c = conn()
        try:
            return covers.applies(c, min(max(hours, 1), 24 * 7))
        finally:
            c.close()

    @app.get("/api/v1/covers/bulk")
    def api_bulk_plan() -> dict:
        """The bulk fix: each odd album (no cover, or not square) whose folder
        holds a square image named as the front, and the image it would take."""
        c = conn()
        try:
            plan = covers.bulk_plan(c)
        finally:
            c.close()
        return {"total": len(plan), "items": plan}

    @app.post("/api/v1/covers/bulk")
    def api_bulk_run(body: BulkBody, request: Request) -> dict:
        """Queue a cover-apply for each ticked row (a person's session only):
        a row changed since the plan, or with another pick now, is skipped."""
        name = person(request)
        if not name:
            raise Refused("bulk-needs-a-person", "the bulk fix runs only from a signed-in person's session", 403)
        c = conn()
        try:
            return covers.bulk_run(c, [i.model_dump() for i in body.items], name)
        finally:
            c.close()

    @app.get("/api/v1/covers/{album_id}")
    def api_cover(album_id: int):
        """One album: its current cover, problems, candidates, last decision,
        version (also the ETag)."""
        c = conn()
        try:
            d = view(row_of(c, album_id), full=True)
            d["tasks"] = [dict(t) for t in c.execute(
                f"SELECT id, state, step, note, who, updated FROM tasks WHERE kind = '{covers.APPLY}'"
                " AND json_extract(args, '$.album_id') = ? ORDER BY id DESC LIMIT 10", (album_id,))]  # fmt: skip
        finally:
            c.close()
        return JSONResponse(d, headers={"ETag": f'"{d["version"]}"'})

    @app.post("/api/v1/covers/scan")
    def api_scan(request: Request, body: ScanBody | None = None) -> dict:
        """A covers-scan task over beets' library; caa: also ask the Cover
        Art Archive whether each release has a front (cached)."""
        body = body or ScanBody()
        c = conn()
        try:
            if c.execute(f"SELECT 1 FROM tasks WHERE kind = '{covers.SCAN}' AND state IN ('queued', 'running')"
                         ).fetchone():  # fmt: skip
                raise Refused("task-open", "a covers scan is queued already")
            return {"task": tasks.enqueue(c, covers.SCAN, {"caa": body.caa}, who=who(request))}
        finally:
            c.close()

    @app.post("/api/v1/covers/lookup")
    def api_lookup_all(request: Request) -> dict:
        """A covers-lookup task over the odd albums: Discogs, iTunes and
        Deezer, by each album's ids (those looked up before are skipped)."""
        c = conn()
        try:
            if c.execute(f"SELECT 1 FROM tasks WHERE kind = '{covers.LOOKUP}' AND state IN ('queued', 'running')"
                         " AND json_extract(args, '$.album_id') IS NULL").fetchone():  # fmt: skip
                raise Refused("task-open", "a lookup of the odd albums is queued already")
            return {"task": tasks.enqueue(c, covers.LOOKUP, {}, who=who(request))}
        finally:
            c.close()

    @app.post("/api/v1/covers/{album_id}/lookup")
    def api_lookup(album_id: int, request: Request) -> dict:
        """One album looked up by its ids, again even when it was before."""
        c = conn()
        try:
            r = row_of(c, album_id)
            if "no-folder" in covers.codes(json.loads(r["problems"] or "[]")):
                raise Refused("no-folder", "the album's folder is not there", 409)
            return {"task": tasks.enqueue(c, covers.LOOKUP, {"album_id": album_id}, who=who(request))}
        finally:
            c.close()

    @app.get("/api/v1/covers/{album_id}/web")
    def api_web(album_id: int, url: str, size: int = 360):
        """A preview of an image the album's lookup found (fetched once, kept)."""
        c = conn()
        try:
            cands = json.loads(row_of(c, album_id)["candidates"] or "[]")
        finally:
            c.close()
        if not any(x.get("kind") == "web" and x.get("url") == url for x in cands[1:]):
            raise Refused("not-found", "not an image the album's lookup found", 404)
        try:
            data = covers.web_image(settings, url)
        except NetError as e:
            raise Refused("unreachable", str(e), 502) from None
        if not data:
            raise Refused("no-front", "the image is not there any more", 404)
        try:
            return Response(thumb(data, min(max(size, 64), 1200), None), media_type="image/jpeg", headers=IMG_HEADERS)
        except Exception:  # noqa: BLE001 -- an image Pillow cannot read
            raise Refused("unreadable", "the image cannot be read", 415) from None

    @app.post("/api/v1/covers/{album_id}/apply")
    def api_apply(album_id: int, body: ChoiceBody, request: Request, dry_run: bool = False,
                  if_match_: str | None = Header(None, alias="If-Match"),
                  idempotency_key: str | None = Header(None)) -> dict:  # fmt: skip
        """Apply a choice: a cover-apply task (keep is recorded at once).
        Needs If-Match: <version>."""
        version = if_match(if_match_)
        c = conn()
        try:
            r = row_of(c, album_id)
            if r["version"] != version:
                raise Refused("version-changed", f"the row changed: version {r['version']}, not {version}",
                              version=r["version"])  # fmt: skip
            choice = covers.normalise_choice(r, body.model_dump(exclude_none=True))
            if dry_run:
                return {"dry_run": True, "album_id": album_id, "choice": choice}
            if choice["kind"] == "keep":
                covers.keep(c, album_id, who(request))
                return {"kept": album_id, "version": row_of(c, album_id)["version"]}
            return idempotent(c, idempotency_key, f"POST /covers/{album_id}/apply",
                              lambda: (covers.queue_apply(c, album_id, choice, who(request), version),
                                       who(request)))  # fmt: skip
        finally:
            c.close()

    @app.get("/api/v1/covers/{album_id}/join")
    def api_join(album_id: int, a: str, b: str, size: int = 1000):
        """Two images of the album's folder joined where they overlap, at most
        `size` px a side. X-Full-Size: the joined image's own size, which a
        square drawn on it is measured in; X-Join-Doubtful: 1 when the two
        hardly match (likely not parts of one image)."""
        from . import join

        c = conn()
        try:
            row = row_of(c, album_id)
        finally:
            c.close()
        folder, source = row["path"], covers.source_in(row)
        pa, pb = covers.at(folder, source, a), covers.at(folder, source, b)
        if pa == pb:
            raise Refused("bad-choice", "two different images are joined", 422)
        try:
            if any(thumbs.needs_child(x, None)[0] for x in (pa, pb)):
                raise Refused("too-big", "an image this big is not joined here", 413)
            with decoding(JOIN_PX):
                p = join_plan(pa, pb)
                im = join.joined(pa, pb, p, min(1.0, min(max(size, 200), 1200) / max(p["size"])))
                out = io.BytesIO()
                im.save(out, "JPEG", quality=85)
        except join.NoJoin as e:
            raise Refused("no-join", str(e), 422) from None
        except Refused:
            raise
        except Exception:  # noqa: BLE001 -- an image Pillow cannot read
            raise Refused("unreadable", "the images cannot be read", 415) from None
        headers = IMG_HEADERS | {"X-Full-Size": "x".join(map(str, p["size"])),
                                 "X-Join-Doubtful": "1" if p["err"] > join.DOUBTFUL else "0"}  # fmt: skip
        return Response(out.getvalue(), media_type="image/jpeg", headers=headers)

    @app.get("/api/v1/covers/{album_id}/image/{path:path}")
    def api_image(album_id: int, path: str, size: int | None = None, crop: str | None = None, turn: int = 0):
        """An image under the album's folder (or, for an "@source/" path, the
        torrent folder its files are seeded from); nothing outside them. turn:
        degrees clockwise (a scan made on its side), before any crop."""
        c = conn()
        try:
            row = row_of(c, album_id)
        finally:
            c.close()
        target = covers.at(row["path"], covers.source_in(row), path)
        if crop not in (None, "left", "right"):
            raise Refused("bad-crop", "crop is left or right", 422)
        turn = covers.turn_of({"turn": turn})
        if size is None and crop is None and not turn:
            if ext_of(target) not in IMAGE_TYPES:
                raise Refused("not-an-image", "only image files are served", 403)
            return FileResponse(target, media_type=IMAGE_TYPES[ext_of(target)], headers=IMG_HEADERS)
        try:
            data = thumb(target, min(max(size, 64), 1200) if size else None, crop, turn)
        except thumbs.TooBig:
            raise Refused("too-big", "the image is too big to preview here; open it full size", 413) from None
        except Exception:  # noqa: BLE001 -- an image Pillow cannot read
            raise Refused("unreadable", "the image cannot be read", 415) from None
        return Response(data, media_type="image/jpeg", headers=IMG_HEADERS)

    @app.get("/api/v1/covers/{album_id}/embedded")
    def api_embedded(album_id: int, size: int = 360):
        """The cover embedded in the album's file the scan read (an album with
        no cover file: what a music server shows), at most `size` px a side."""
        c = conn()
        try:
            row = row_of(c, album_id)
        finally:
            c.close()
        cands = json.loads(row["candidates"] or "[]")
        e = (cands[0] if cands else {}).get("embedded") or {}
        p = covers.audio_inside(row["path"], e["file"]) if e.get("file") else ""
        data = covers.embedded_front(p) if p else None
        if not data:
            raise Refused("no-embedded", "the album's files carry no cover the scan found", 404)
        try:
            out = thumb(data, min(max(size, 64), 1200), None)
        except Exception:  # noqa: BLE001 -- an image Pillow cannot read
            raise Refused("unreadable", "the image cannot be read", 415) from None
        return Response(out, media_type="image/jpeg", headers=IMG_HEADERS)

    @app.get("/api/v1/covers/{album_id}/caa/{which}")
    def api_caa(album_id: int, which: str, size: int = 250):
        """The Cover Art Archive's thumbnail (250 or 500 px) of the album's
        release front (which=release) or release-group front (which=group)."""
        if which not in ("release", "group"):
            raise Refused("bad-caa", "release or group", 422)
        c = conn()
        try:
            cands = json.loads(row_of(c, album_id)["candidates"] or "[]")
        finally:
            c.close()
        cur = cands[0] if cands else {}
        mbid = cur.get("mb_albumid" if which == "release" else "mb_releasegroupid") or ""
        if not UUID.fullmatch(mbid):
            raise Refused("no-release", "the album has no MusicBrainz id for that", 404)
        if not caa_client:
            caa_client.append(covers.client_for(settings))
        kind = "release" if which == "release" else "release-group"
        try:
            data = caa_client[0].get_bytes(f"{COVERARTARCHIVE}/{kind}/{mbid}/front-{500 if size > 250 else 250}",
                                           5_000_000)  # fmt: skip
        except NetError as e:
            raise Refused("caa-unreachable", str(e), 502) from None
        if not data:
            raise Refused("no-front", "the Cover Art Archive has no front for it", 404)
        return Response(data, media_type="image/jpeg", headers=IMG_HEADERS)
