"""The New releases page and its API (releases.py), and getting one of them
through Prowlarr and qBittorrent (torrents.py).

  GET  /releases                                the page
  GET  /api/v1/releases                         the same, as JSON
  POST /api/v1/releases/check                   read ListenBrainz's list now
  POST /api/v1/releases/follow                  {"artist": id, "follow": bool}
  GET  /api/v1/releases/torrents                how far the sent ones are
  POST /api/v1/releases/{group}/hide            {"hidden": bool}
  GET  /api/v1/releases/{group}/search?query=   torrents for it
  POST /api/v1/releases/{group}/get             {"id": one of the results}

Nothing is downloaded but by `get`, one release at a time."""

from contextlib import closing
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from . import bring, db, releases, tasks, torrents
from .review import Refused

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


class FollowBody(BaseModel):
    artist: str = Field(max_length=36)
    follow: bool


class HideBody(BaseModel):
    hidden: bool


class GetBody(BaseModel):
    id: str = Field(max_length=64)


def register(app: FastAPI, settings, status, who) -> None:
    found = torrents.Found()

    def conn():
        return closing(db.connect(settings.app_db))

    def row(c, group: str):
        r = c.execute("SELECT * FROM new_releases WHERE group_id = ?", (group,)).fetchone()
        if r is None:
            raise Refused("no-such-release", "no such release in the list", 404)
        return r

    def open_check(c) -> int | None:
        t = c.execute("SELECT id FROM tasks WHERE kind = ? AND state IN ('queued', 'running')", (releases.KIND,))
        t = t.fetchone()
        return t["id"] if t else None

    def data(c) -> dict:
        last = c.execute(
            "SELECT state, note, error FROM tasks WHERE kind = ? ORDER BY id DESC LIMIT 1", (releases.KIND,)
        )
        last = last.fetchone()
        return {
            "configured": releases.configured(settings), **releases.listing(c, settings), "checking": open_check(c),
            "trouble": (last["note"] or last["error"] or "") if last and last["state"] in ("stopped", "failed") else "",
            "can_search": torrents.can_search(settings), "can_send": torrents.can_send(settings),
        }  # fmt: skip

    @app.get("/releases", response_class=HTMLResponse, include_in_schema=False)
    def releases_page(request: Request):
        with conn() as c:
            ctx = data(c)
        return TEMPLATES.TemplateResponse(request, "releases.html", {"d": ctx, "kinds": releases.KINDS})

    @app.get("/api/v1/releases")
    def api_releases() -> dict:
        """New (`out`) and coming (`coming`) releases by the library's album
        artists that the library does not have, `sent` to the torrent client,
        and `hidden` ones. `kind`: album, ep, soundtrack, live, compilation,
        remix, single or other. `query`: what to search for."""
        with conn() as c:
            return data(c)

    @app.post("/api/v1/releases/check")
    def api_check(request: Request) -> dict:
        """Queue the check that otherwise runs once a day."""
        if not releases.configured(settings):
            raise Refused("not-configured", "no beets library", 409)
        with conn() as c:
            return {"task": open_check(c) or tasks.enqueue(c, releases.KIND, who=who(request))}

    @app.post("/api/v1/releases/follow")
    def api_follow(body: FollowBody, request: Request) -> dict:
        """Leave an artist's releases out from now on, or show them again."""
        if not releases.UUID.fullmatch(body.artist):
            raise Refused("bad-artist", "an artist's MusicBrainz id", 422)
        name = releases.Shelf(settings).artists.get(body.artist, "")
        with conn() as c:
            releases.follow(c, body.artist, name, body.follow, who(request))
        return {"artist": body.artist, "name": name, "follow": body.follow}

    @app.get("/api/v1/releases/torrents")
    def api_torrents() -> dict:
        """How far the sent releases are at the torrent client, by group.
        `folder`: its folder in the downloads, once it is done and there."""
        with conn() as c:
            sent = {r["group_id"]: r["torrent"] for r in c.execute(
                "SELECT group_id, torrent FROM new_releases WHERE state = 'sent'")}  # fmt: skip
        if not sent or not torrents.can_send(settings):
            return {}
        have = torrents.Qbittorrent(settings).torrents(sorted(set(sent.values())))
        tops = set(bring.top_folders(settings)) if bring.configured(settings) else set()
        out = {}
        for g, h in sent.items():
            t = have.get(h) or {"name": "", "progress": 0, "done": False, "state": "no longer there", "folder": ""}
            out[g] = {**t, "folder": t["folder"] if t["done"] and t["folder"] in tops else ""}
        return out

    @app.post("/api/v1/releases/{group}/hide")
    def api_hide(group: str, body: HideBody, request: Request) -> dict:
        """Out of the list, or back into it. A sent one goes back, too: the
        torrent itself stays as it is."""
        with conn() as c:
            row(c, group)
            c.execute("UPDATE new_releases SET state = ?, who = ?, updated = ? WHERE group_id = ?",
                      ("hidden" if body.hidden else "", who(request), db.now(), group))  # fmt: skip
        return {"group": group, "hidden": body.hidden}

    @app.get("/api/v1/releases/{group}/search")
    def api_search(group: str, query: str = "") -> dict:
        """Torrents for it over Prowlarr's indexers, the best seeded first."""
        if not torrents.can_search(settings):
            raise Refused("not-configured", "no Prowlarr (YAMLO_PROWLARR_URL, _API_KEY)", 409)
        with conn() as c:
            r = row(c, group)
        query = " ".join(query.split())[:200] or releases.query_for(r["artist"], r["title"])
        return {"query": query, "results": found.add(torrents.search(settings, query))}

    @app.post("/api/v1/releases/{group}/get")
    def api_get(group: str, body: GetBody, request: Request) -> dict:
        """Send a result of the search to the torrent client."""
        if not torrents.can_send(settings):
            raise Refused("not-configured", "no qBittorrent (YAMLO_QBITTORRENT_URL)", 409)
        with conn() as c:
            row(c, group)
        x = found.get(body.id)
        h, torrent, magnet = torrents.take(settings, x["url"])
        t, before = torrents.Qbittorrent(settings).add(h, torrent, magnet)
        with conn() as c:
            c.execute("UPDATE new_releases SET state = 'sent', torrent = ?, torrent_name = ?, who = ?, updated = ?"
                      " WHERE group_id = ?", (h, t["name"] or x["title"], who(request), db.now(), group))  # fmt: skip
            tasks.event(c, "release sent", who(request), group=group, title=x["title"], indexer=x["indexer"],
                        before=before)  # fmt: skip
        return {"group": group, "name": t["name"] or x["title"], "before": before}
