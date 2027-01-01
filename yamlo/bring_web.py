"""The Downloads pages and their API: which releases of the downloads folder
an artist lacks, bringing them in as hard links, and giving up old ones.

  GET  /downloads, /downloads/{artist}        the folders by artist, and what a
                                              comparison covered of them
                                              (bring_folders.py); one artist compared
  GET  /api/v1/downloads, /api/v1/downloads/{artist}   the same, as JSON
  POST /api/v1/downloads                      {"every": bool}: tick every pressing,
                                              or one copy of each album
  POST /api/v1/downloads/{artist}/compare     {"also"?: folders of the
                                              downloads to count in}: reads only
  POST /api/v1/downloads/{artist}/various     {"various": bool}: a collection, held
                                              against the whole library, or an
                                              artist (various.py)
  POST /api/v1/downloads/{artist}/bring       {"bring": [...], "drop": [...]}
  POST /api/v1/downloads/{artist}/put-back    {"folder"}

Nothing is deleted here: old releases are set aside, and their delete
(`replaced`) is run by a person on /deletes, once the import is through."""

import json
from collections import Counter
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from . import bring, bring_folders, db, spares, tasks, various
from .review import Refused

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


class CompareBody(BaseModel):
    also: list[str] = Field([], max_length=5000)
    various: bool = False


class VariousBody(BaseModel):
    various: bool


class ChoiceBody(BaseModel):
    every: bool


class BringBody(BaseModel):
    bring: list[str] = Field([], max_length=5000)
    drop: list[str] = Field([], max_length=5000)


class BackBody(BaseModel):
    folder: str


def _albums(new: list[dict]) -> list[dict]:
    """The releases for the page: the copies of one album together, the one
    that is ticked first; sets of several albums at the end. `none`: no copy
    of the album is ticked, brought in or in the library as an album."""
    groups, sets = {}, []
    for i, r in enumerate(new):
        ids = {c["album"] for c in r.get("copies", [])}
        if len(ids) > 1 and any(c["copies"] > 1 for c in r["copies"]):
            sets.append(i)
        else:
            groups.setdefault(min(ids, default=f"-{i}"), []).append(i)
    out = [sorted(g, key=lambda i: (not (new[i]["here"] or new[i]["pick"]), i)) for g in groups.values()]
    out.sort(key=lambda g: len(g) == 1)

    def none(g: list[int]) -> bool:
        return not any(new[i]["here"] or new[i]["pick"] or any(c["shelf"] for c in new[i]["copies"]) for i in g)

    return [{"title": "copies", "rows": g, "none": none(g)} for g in out if len(g) > 1] + [
        {"title": title, "rows": rows, "none": False} for title, rows in (
            ("sets", sets), ("single", [g[0] for g in out if len(g) == 1])) if rows]  # fmt: skip


def _said(new: list[dict], i: int) -> dict:
    """In words, how a release differs from the copies that are ticked."""
    ranges, lines, more = [], [], []
    if new[i].get("unsplit"):
        lines.append(("warn", "a disc that neither plays whole nor can be cut: it would wait in Review", ""))
    for c in new[i].get("copies", []):
        if c["range"] is not None:
            ranges.append(c["range"])
        if c["shelf"]:
            lines.append(("ok", "in the library, inside a box" if c.get("boxed") else "in the library", ""))
        if c["copies"] < 2 or c["than"] == i:
            continue
        than = new[c["than"]]["folder"]
        if c["same"]:
            lines.append(("muted", "the same sound as", than))
        elif c["same"] is None:
            lines.append(("muted", "not measured against", than))
        else:
            by = f": {c['range']} dB, not {c['than_range']} as in" if c["range"] and c["than_range"] else " than"
            lines.append(("", f"another master{by}", than))
        if c["short"]:
            lines.append(("warn", f"{c['short']} s shorter than the other copies", ""))
        if c["vinyl"]:
            lines.append(("warn", "a vinyl rip", ""))
        more += c["more"]
    span = "" if not ranges else f"{min(ranges)}" + (f"–{max(ranges)}" if max(ranges) > min(ranges) else "")
    return {"range": span, "lines": list(dict.fromkeys(lines)), "more": more}


def register(app: FastAPI, settings, status, who) -> None:
    stamps = bring_folders.Stamps()

    def conn():
        return db.connect(settings.app_db)

    def open_tasks(c, artist: str | None = None) -> list[dict]:
        rows = c.execute("SELECT id, kind, state, args FROM tasks WHERE kind IN (?, ?, 'put-back')"
                         " AND state IN ('queued', 'running') ORDER BY id", (bring.COMPARE, bring.BRING))  # fmt: skip
        out = [{"task": t["id"], "kind": t["kind"], "state": t["state"],
                "artist": json.loads(t["args"]).get("artist", "")} for t in rows]  # fmt: skip
        return [t for t in out if artist is None or t["artist"] == artist]

    def comparing(waiting: list[dict]) -> set[str]:
        return {t["artist"] for t in waiting if t["kind"] == bring.COMPARE}

    def known(artist: str) -> None:
        if not bring.configured(settings):
            raise Refused("not-configured", "no music root, work dir or downloads folder", 409)
        if not bring.good_name(settings, artist):
            raise Refused("bad-artist", f"not an artist's folder: {artist}", 422)

    def listing(c) -> dict:
        if not bring.configured(settings):
            return {"configured": False, "every": False, "by_artist": [], "no_artist": [], "names": {},
                    "folders": [], "artists": [], "compared": [], "open": []}  # fmt: skip
        waiting = open_tasks(c)
        out = bring_folders.listing(c, settings, stamps, comparing(waiting))
        done = [
            {"artist": b["artist"], "updated": b["updated"], **b["summary"]} for b in out["by_artist"] if b["summary"]
        ]
        return {
            "configured": True,
            "every": bool(tasks.setting(c, bring.EVERY)),
            **out,
            "compared": sorted(done, key=lambda d: d["artist"]),
            "open": waiting,
        }

    def one(c, artist: str) -> dict:
        known(artist)
        r = c.execute("SELECT * FROM brings WHERE artist = ?", (artist,)).fetchone()
        compared, waiting = bool(r and r["result"]), open_tasks(c, artist)
        block = bring_folders.listing(c, settings, stamps, comparing(waiting), only=artist)["by_artist"][0]
        return {
            "artist": artist, "status": bring.status_of(c, artist), "target": bring.folder_for(c, settings, artist),
            "ran_before": bring.ran_before(c, settings, artist), "aside": bring.aside(settings, artist),
            "also": json.loads(r["also"]) if r else [], "updated": r["updated"] if compared else "",
            "every": bool(tasks.setting(c, bring.EVERY)),
            "summary": json.loads(r["summary"]) if compared else None,
            "result": json.loads(r["result"]) if compared else None, "open": waiting,
            "block": block, "spares": dict(Counter(r["state"] for r in spares.rows(c, artist))),
        }  # fmt: skip

    @app.get("/downloads", response_class=HTMLResponse, include_in_schema=False)
    def downloads_page(request: Request):
        c = conn()
        try:
            ctx = listing(c)
        finally:
            c.close()
        return TEMPLATES.TemplateResponse(request, "downloads.html", ctx)

    @app.get("/downloads/{artist}", response_class=HTMLResponse, include_in_schema=False)
    def downloads_artist_page(request: Request, artist: str):
        c = conn()
        try:
            a = one(c, artist)
        finally:
            c.close()
        r = a["result"] or {"new": [], "old": [], "tops": []}
        shown = _albums(r["new"])
        theirs = {x["folder"] for x in a["block"]["folders"]}
        rest = [f for f in bring.top_folders(settings) if f not in theirs]
        return TEMPLATES.TemplateResponse(request, "downloads_artist.html", {
            "a": a, "r": r, "rest": rest, "shown": shown, "said": [_said(r["new"], i) for i in range(len(r["new"]))],
        })  # fmt: skip

    @app.get("/api/v1/downloads")
    def api_list() -> dict:
        """`by_artist`: for each artist the folders at the top of the downloads,
        each `not compared`, `changed` since, `compared`, or `unchecked` (the
        disk was slow: ask again), with its number of releases; `also` is what
        to send to `compare` so that none is left out; `various` says that it
        is a collection, not an artist. `no_artist`: the folders no artist has,
        and `names` what to compare each as with `various`. `folders`: every folder with the artist its name holds.
        `compared`: the artists compared so far."""
        c = conn()
        try:
            return listing(c)
        finally:
            c.close()

    @app.get("/api/v1/downloads/{artist}")
    def api_one(artist: str) -> dict:
        """One artist's comparison. `block`: the artist's folders, as in the
        list of all. In `result`, `new`: releases of the downloads, `fresh`
        the titles neither the old folder nor the library has, `adds` whether
        that makes it worth having beside the old folder, `pick` the one copy
        of each album to take, `every` whether to take it when every pressing is
        wanted (`every` beside `result`: the person's choice), `unsplit` whether it has a disc image the import
        can neither play whole nor cut (never picked), `copies` its discs against the copies in other
        releases: dynamic range in dB, whether `than` (a number in `new`) is
        the same master, seconds missing, titles only this one has, `boxed` whether
        the library has the album only inside a box. `old`: the
        artist's own releases, a row per track: title, the numbers of the
        `new` releases that have it, whether the library has it, whether what
        has it is as good (lossless, or the old one is lossy too), and the
        numbers of the other `old` releases that have it."""
        c = conn()
        try:
            return one(c, artist)
        finally:
            c.close()

    @app.post("/api/v1/downloads")
    def api_choice(body: ChoiceBody, request: Request) -> dict:
        """What is ticked on every artist's page: every pressing, or one copy
        of each album. It changes nothing else."""
        c = conn()
        try:
            tasks.set_setting(c, bring.EVERY, "on" if body.every else "", who(request))
        finally:
            c.close()
        return {"every": body.every}

    @app.post("/api/v1/downloads/{artist}/compare")
    def api_compare(artist: str, body: CompareBody, request: Request) -> dict:
        """Queue the comparison. It only reads. `also` is kept for the next one.
        `various`: this is a collection from now on (see `various` below)."""
        known(artist)
        for f in body.also:
            if f not in bring.top_folders(settings):
                raise Refused("no-such-folder", f"not a folder of the downloads: {f}", 422)
        c = conn()
        try:
            row = c.execute("SELECT also FROM brings WHERE artist = ?", (artist,)).fetchone()
            also = sorted({*(json.loads(row["also"]) if row else []), *body.also})
            c.execute("INSERT INTO brings (artist, also, updated) VALUES (?, ?, ?)"
                      " ON CONFLICT (artist) DO UPDATE SET also = excluded.also",
                      (artist, json.dumps(also, ensure_ascii=False), db.now()))  # fmt: skip
            if body.various:
                various.mark(c, artist, True, who(request))
            for t in open_tasks(c, artist):
                if t["kind"] == bring.COMPARE and t["state"] == "queued":
                    return {"task": t["task"]}
            return {"task": tasks.enqueue(c, bring.COMPARE, {"artist": artist}, who=who(request))}
        finally:
            c.close()

    @app.post("/api/v1/downloads/{artist}/various")
    def api_various(artist: str, body: VariousBody, request: Request) -> dict:
        """Whether the name is a collection: soundtracks, a compilation. Its
        block moves to Various Artists, and its next comparison looks in the
        whole library, album by album, instead of under one name."""
        known(artist)
        c = conn()
        try:
            various.mark(c, artist, body.various, who(request))
        finally:
            c.close()
        return {"various": body.various}

    @app.post("/api/v1/downloads/{artist}/bring")
    def api_bring(artist: str, body: BringBody, request: Request) -> dict:
        """Queue it: `bring` as hard links into the artist's folder, `drop`
        out of it and set aside. Nothing is copied or deleted."""
        known(artist)
        c = conn()
        try:
            if any(t["kind"] != bring.COMPARE for t in open_tasks(c, artist)):
                raise Refused("busy", f"{artist} is being changed already", 409)
            try:
                args = bring.choose(c, settings, artist, body.bring, body.drop)
            except ValueError as e:
                raise Refused("bad-choice", str(e), 422) from None
            return {"task": tasks.enqueue(c, bring.BRING, args, who=who(request)), "folder": args["target"]}
        finally:
            c.close()

    @app.post("/api/v1/downloads/{artist}/put-back")
    def api_back(artist: str, body: BackBody, request: Request) -> dict:
        """Queue the way back of a release that was set aside."""
        known(artist)
        c = conn()
        try:
            if body.folder not in [x["folder"] for x in bring.aside(settings, artist)]:
                raise Refused("not-aside", f"not set aside: {body.folder}", 404)
            args = {"artist": artist, "target": artist, "folder": body.folder}
            return {"task": tasks.enqueue(c, "put-back", args, who=who(request))}
        finally:
            c.close()
