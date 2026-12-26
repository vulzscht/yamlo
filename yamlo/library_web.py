"""The Library and Split albums pages and their API.

Reading is beets' database, opened read-only (`library`). The writes are
tasks the worker runs, as the rest of /api/v1: `dry_run=true` says what a
write would do and writes nothing; a request that makes a task takes an
`Idempotency-Key`; a refusal is JSON {"detail", "rule"}.

  GET  /api/v1/library/albums?query=          albums by album artist, title,
                                              track artist or path
  GET  /api/v1/library/albums/{id}            one album: fields, folder,
                                              items with their tags and ids
  POST /api/v1/library/albums/{id}/rematch    {"release"}: a `rematch` task
                                              (a MusicBrainz release, or a
                                              Discogs one: its link or
                                              "discogs:<id>"); dry_run: the
                                              album beside the release
                                              (titles, lengths, counts,
                                              discs) and `refused`, why the
                                              task would refuse it; no task
  GET  /api/v1/split-albums                   the split-albums report
  POST /api/v1/library/albums/{id}/albumartist {"value"}: a `set-albumartist`
                                              task; dry_run: each item's
                                              album artist now and after
  POST /api/v1/split-albums/pair              {"folder", "albums", "move",
                                              "name", "double"}: a
                                              `split-pair` task (one album
                                              into its own folder; double:
                                              the pair on Doubles); dry_run:
                                              which album moves where
  GET  /api/v1/library/suspects               albums without a release, the
                                              suspects of the last check,
                                              its progress
  POST /api/v1/library/check                  {"again"}: a `library-check`
                                              task (each matched album
                                              against its release)

A re-match moves and tags files but deletes nothing, so an agent's write
token may ask for one (deletes stay a person's).
"""

from pathlib import Path

from fastapi import FastAPI, Header, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from . import db, library, rematch, split_pair, splits, suspects, tasks
from .net import NetError
from .review import Refused
from .review_web import idempotent
from .wholes import file as filing
from .wholes import later
from .wholes import store as wholes

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


class RematchBody(BaseModel):
    release: str
    dry_run: bool = False
    keep_titles: bool = False  # a Discogs release: the track titles stay as they are


class AlbumArtistBody(BaseModel):
    value: str
    dry_run: bool = False


class PairBody(BaseModel):
    folder: str
    albums: list[int]
    move: int | None = None
    name: str = ""
    double: bool = False
    dry_run: bool = False


class CheckBody(BaseModel):
    again: bool = False


def register(app: FastAPI, settings, status, who) -> None:
    # beets keeps paths relative to its music directory
    base = str(settings.library_dir or "")

    def conn():
        return db.connect(settings.app_db)

    def lib():
        path = library.db_path(settings)
        if path is None or not path.is_file():
            raise Refused("no-library", "beets' library database is not there", 503)
        return library.connect_ro(path)

    def whole(album_id: int) -> dict:
        c = conn()
        try:
            a = wholes.get(c, album_id)
        finally:
            c.close()
        if a is None:
            raise Refused("no-such-album", f"no whole-disc album {album_id}", 404)
        return a

    def one(album_id: int) -> dict:
        if wholes.is_whole(album_id):
            return wholes.view(whole(album_id))
        c = lib()
        try:
            a = library.album(c, album_id, base)
        finally:
            c.close()
        if a is None:
            raise Refused("no-such-album", f"beets has no album {album_id}", 404)
        return a

    def not_busy(c, album_id: int) -> None:
        t = rematch.open_task(c, album_id)
        if t:
            raise Refused("task-open", f"task {t['id']} ({t['kind']}) is {t['state']} for album {album_id}", 409)

    @app.get("/library", response_class=HTMLResponse, include_in_schema=False)
    def library_page(request: Request, query: str = ""):
        return TEMPLATES.TemplateResponse(request, "library.html", {"query": query, "who": who(request)})

    @app.get("/api/v1/library/albums")
    def api_albums(query: str = "", limit: int = 100) -> list[dict]:
        """beets' albums and those kept as whole discs (`whole`, a negative id)."""
        limit = max(1, min(limit, 1000))
        c, own = lib(), conn()
        try:
            both = library.search(c, query, limit, base) + wholes.search(own, query, limit)
        finally:
            c.close()
            own.close()
        both.sort(key=lambda a: ((a.get("albumartist") or "").casefold(), (a.get("album") or "").casefold()))
        return both[:limit]

    @app.get("/api/v1/library/albums/{album_id}")
    def api_album(album_id: int) -> dict:
        return one(album_id)

    @app.post("/api/v1/library/albums/{album_id}/rematch")
    def api_rematch(album_id: int, body: RematchBody, request: Request, dry_run: bool = False,
                    idempotency_key: str | None = Header(None)) -> dict:  # fmt: skip
        """The album onto another release, in place: a task (it moves and
        tags files; extras stay with the album). dry_run: the diff."""
        rid = rematch.release_id(body.release)
        if not rid:
            raise Refused("bad-release", "a MusicBrainz or Discogs release id or release link", 422)
        disc = whole(album_id) if wholes.is_whole(album_id) else None
        a = one(album_id)
        if dry_run or body.dry_run:
            try:
                rel = rematch.fetch_release(settings, rid)
            except NetError as e:
                where = "Discogs" if rematch.is_discogs(rid) else "MusicBrainz"
                raise Refused(f"{where.lower()}-unreachable", f"{where} release {rid}: {e}", 502) from None
            if disc:
                rel, raw = later.shaped(disc, rel), rel
                c = conn()
                try:
                    why = later.refusal(c, disc, rel)
                finally:
                    c.close()
                return {"dry_run": True, **rematch.diff(a, raw if isinstance(rel, str) else rel), "refused": why}
            return {"dry_run": True, **rematch.diff(a, rel), "refused": rematch.refusal(settings, a)}
        c = conn()
        try:

            def create():
                not_busy(c, album_id)
                if disc:
                    return later.queue(c, later.REMATCH, album_id, who(request), release=rid), who(request)
                opts = {"keep_titles": True} if body.keep_titles and rematch.is_discogs(rid) else {}
                return rematch.queue(c, album_id, rid, who=who(request), **opts), who(request)

            return idempotent(c, idempotency_key, f"POST /library/albums/{album_id}/rematch {rid}", create)
        finally:
            c.close()

    @app.post("/api/v1/library/albums/{album_id}/undo")
    def api_undo(album_id: int, request: Request, idempotency_key: str | None = Header(None)) -> dict:
        """A whole-disc album back in the inbox, for another pick (a task)."""
        if not wholes.is_whole(album_id):
            raise Refused("not-whole", "an album of beets is taken back from its review card", 422)
        whole(album_id)
        c = conn()
        try:

            def create():
                not_busy(c, album_id)
                return later.queue(c, later.UNDO, album_id, who(request)), who(request)

            return idempotent(c, idempotency_key, f"POST /library/albums/{album_id}/undo", create)
        finally:
            c.close()

    @app.post("/api/v1/library/albums/{album_id}/remove")
    def api_remove(album_id: int, request: Request, idempotency_key: str | None = Header(None)) -> dict:
        """The plan of a whole-disc album's delete; a person runs it on
        /deletes. The downloads keep the discs."""
        if not wholes.is_whole(album_id):
            raise Refused("not-whole", "only an album kept as whole discs", 422)
        whole(album_id)
        c = conn()
        try:

            def create():
                not_busy(c, album_id)
                args = {"kind": filing.REMOVE, "target": str(album_id)}
                return tasks.enqueue(c, "delete-plan", args, who=who(request)), who(request)

            return idempotent(c, idempotency_key, f"POST /library/albums/{album_id}/remove", create)
        finally:
            c.close()

    @app.get("/split-albums", response_class=HTMLResponse, include_in_schema=False)
    def split_page(request: Request):
        return TEMPLATES.TemplateResponse(request, "split_albums.html", {"r": report(True), "who": who(request)})

    def report(moves: bool) -> dict:
        from .pipeline import work_dir

        path = library.db_path(settings)
        if path is None or not path.is_file():
            raise Refused("no-library", "beets' library database is not there", 503)
        work = work_dir(settings) if moves and (settings.work_dir or settings.music_root) else None
        return splits.report(path, work, base)

    @app.get("/api/v1/split-albums")
    def api_splits(moves: bool = True) -> dict:
        """Albums without one album artist, folders of several albums, and
        (moves=true) source folders whose files went to two albums."""
        return report(moves)

    @app.post("/api/v1/split-albums/pair")
    def api_pair(body: PairBody, request: Request, dry_run: bool = False,
                 idempotency_key: str | None = Header(None)) -> dict:  # fmt: skip
        """One album of a shared folder into a folder of its own (a task: it
        moves files, deletes none); double: then the pair on Doubles."""
        p = split_pair.plan(settings, body.folder, body.albums, body.move, body.name)
        if dry_run or body.dry_run:
            return {"dry_run": True, "double": body.double, **p}
        c = conn()
        try:

            def create():
                for aid in p["albums"]:
                    not_busy(c, aid)
                t = split_pair.queue(c, p["folder"], p["albums"], p["move"], p["name"], body.double, who=who(request))
                return t, who(request)

            key = f"POST /split-albums/pair {p['folder']} {p['move']} {p['name']} {body.double}"
            return idempotent(c, idempotency_key, key, create)
        finally:
            c.close()

    @app.get("/api/v1/library/suspects")
    def api_suspects() -> dict:
        """Albums without a release; the suspects of the last check (a track
        count, disc count, title or length off from the release); its progress."""
        path = library.db_path(settings)
        if path is None or not path.is_file():
            raise Refused("no-library", "beets' library database is not there", 503)
        c = conn()
        try:
            return suspects.report(settings, path, c)
        finally:
            c.close()

    @app.post("/api/v1/library/check")
    def api_check(body: CheckBody, request: Request, idempotency_key: str | None = Header(None)) -> dict:
        """Check each matched album against its release (reads only)."""
        c = conn()
        try:

            def create():
                t = suspects.open_task(c)
                if t:
                    raise Refused("task-open", f"task {t['id']} (library-check) is {t['state']}", 409)
                return suspects.queue(c, body.again, who=who(request)), who(request)

            return idempotent(c, idempotency_key, f"POST /library/check {body.again}", create)
        finally:
            c.close()

    @app.post("/api/v1/library/albums/{album_id}/albumartist")
    def api_albumartist(album_id: int, body: AlbumArtistBody, request: Request, dry_run: bool = False,
                        idempotency_key: str | None = Header(None)) -> dict:  # fmt: skip
        """One album artist on every item: beets, then each file through the
        guarded write (a task). dry_run: each item's album artist now."""
        value = body.value.strip()
        if not value:
            raise Refused("bad-value", "an album artist is needed", 422)
        if wholes.is_whole(album_id):
            raise Refused("whole", "whole discs: their album artist comes from the release (re-match)", 422)
        a = one(album_id)
        if dry_run or body.dry_run:
            return {"dry_run": True, "album": album_id, "value": value, "now": a.get("albumartist"),
                    "items": [{"id": i["id"], "path": i["path"], "albumartist": i.get("albumartist"),
                               "changes": (i.get("albumartist") or "") != value} for i in a["items"]]}  # fmt: skip
        c = conn()
        try:

            def create():
                not_busy(c, album_id)
                return splits.queue_set(c, album_id, value, who=who(request)), who(request)

            return idempotent(c, idempotency_key, f"POST /library/albums/{album_id}/albumartist {value}", create)
        finally:
            c.close()
