"""The web side: the status page, the Queue page, and their JSON twins.

The OpenAPI document is served at /api/v1/openapi.json; every page's data
and every action has an API route, so an agent can do what a person does
(deletes excepted, which come with their own page).

Who: the name Authentik's forward auth passes (X-authentik-username) goes
into each task and event. A request that changes something must come from
the page itself (its Origin is this host) or be JSON (a browser cannot send
JSON to another site without that site agreeing), so another site's form
cannot act for a signed-in person."""

from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from . import (
    __version__,
    artist_task,
    audit_web,
    bring_web,
    cleanup_web,
    covers_web,
    db,
    deletes_web,
    doubles_web,
    library,
    library_web,
    navidrome_web,
    play_web,
    queue,
    releases_web,
    review_web,
    spares_web,
    swaps_web,
    tasks,
    tokens,
    workflow_web,
)
from . import artists as _artists  # noqa: F401  (registers the scan kind)
from . import picks as _picks  # noqa: F401  (registers the import-picks kind)
from .identify import task as _identify_task  # noqa: F401  (registers the identify kind)
from .settings import Settings
from .settings import load as load_settings
from .wholes import later as _later  # noqa: F401  (registers the kinds of the whole discs, their delete too)
from .wholes import store as wholes

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    app = FastAPI(
        title="yamlo",
        version=__version__,
        openapi_url="/api/v1/openapi.json",
        docs_url="/api/v1/docs",
        redoc_url=None,
    )
    db.open_db(settings.app_db).close()  # migrate once, at start

    @app.middleware("http")
    async def guard(request: Request, call_next):
        """Who makes the request, and whether it may.

        - A bearer token (an agent): only on the API, never beside a
          signed-in person's header, never for managing tokens; a `read`
          token only reads. Who is `token:<name>`.
        - Otherwise, with require_identity, the forward auth's user header.
        - A write from a browser must come from this page (its Origin is this
          host) or be JSON, so another site's form cannot act for a person.
        """
        path = request.url.path
        if path == "/healthz":
            return await call_next(request)
        auth = request.headers.get("authorization", "")
        person = request.headers.get("x-authentik-username", "")
        if auth.lower().startswith("bearer "):
            if person:
                return refuse(403, "token-with-sso", "a token is for a program; a person signs in")
            if not path.startswith("/api/") or path.startswith("/api/v1/tokens"):
                return refuse(403, "token-not-here", "a token reaches the API, and never manages tokens")
            c = db.connect(settings.app_db)
            try:
                row = tokens.check(c, auth[7:].strip())
            finally:
                c.close()
            if row is None:
                return refuse(401, "bad-token", "the token is not known or was revoked")
            if row["scope"] != "write" and request.method not in ("GET", "HEAD", "OPTIONS"):
                return refuse(403, "read-only-token", "this token only reads")
            request.state.who = f"token:{row['name']}"
            return await call_next(request)
        if settings.require_identity and not person:
            return refuse(401, "no-identity", "sign in, or send an agent token")
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("origin")
            host = request.headers.get("host", "")
            json_body = request.headers.get("content-type", "").split(";")[0].strip() == "application/json"
            if (origin and urlsplit(origin).netloc != host) or (not origin and not json_body):
                return refuse(403, "same-origin", "refused: not from this page")
        return await call_next(request)

    def conn():
        # a connection per request: routes run in a thread pool, and an
        # sqlite3 connection belongs to the thread that opened it
        return db.connect(settings.app_db)

    def status() -> dict:
        lib = library.stats(settings.beets_library)
        # a connection per request: routes run in a thread pool, and an
        # sqlite3 connection belongs to the thread that opened it
        conn = db.connect(settings.app_db)
        try:
            workers = [
                {"name": r["name"], "seen": r["seen"], "age_seconds": _age(r["seen"])}
                for r in conn.execute("SELECT name, seen FROM workers ORDER BY seen DESC")
            ]
            task_counts = tasks.counts(conn)
            whole = [wholes.summary(a) for a in wholes.all_there(conn)]
        finally:
            conn.close()
        return {
            "version": __version__,
            "time": db.now(),
            "library": {
                "ok": lib.ok,
                "albums": (lib.albums or 0) + len(whole),
                "items": (lib.items or 0) + sum(a["tracks"] for a in whole),
                "error": lib.error,
            },
            "tasks": task_counts,
            "workers": workers,
        }

    @app.get("/healthz", response_class=PlainTextResponse, include_in_schema=False)
    def healthz() -> str:
        # liveness only: no database, no library; a slow disk must not take
        # the pod out of its Service
        return "ok"

    @app.get("/api/v1/status")
    def api_status() -> dict:
        return status()

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def index(request: Request):
        return TEMPLATES.TemplateResponse(request, "index.html", {"s": status()})

    # ---- the artist queue

    @app.get("/queue", response_class=HTMLResponse, include_in_schema=False)
    def queue_page(request: Request):
        c = conn()
        try:
            q = queue.data(c, settings)
        finally:
            c.close()
        return TEMPLATES.TemplateResponse(request, "queue.html", {"q": q, "s": status(), "who": who(request)})

    @app.get("/api/v1/queue")
    def api_queue() -> dict:
        c = conn()
        try:
            return queue.data(c, settings)
        finally:
            c.close()

    @app.get("/api/v1/artists")
    def api_artists(status: str | None = None, limit: int = 500) -> list[dict]:
        c = conn()
        try:
            sql, params = "SELECT * FROM artists", []
            if status:
                sql += " WHERE status = ? OR status LIKE ?"
                params = [status, f"{status}:%"]
            rows = c.execute(sql + " ORDER BY name LIMIT ?", (*params, limit))
            return [queue._artist(r) for r in rows]
        finally:
            c.close()

    @app.get("/api/v1/artists/{name}")
    def api_artist(name: str) -> dict:
        c = conn()
        try:
            r = c.execute("SELECT * FROM artists WHERE name = ?", (name,)).fetchone()
            if r is None:
                raise HTTPException(404, "no such artist")
            a = queue._artist(r)
            a["tasks"] = [queue._task(t) for t in c.execute(
                "SELECT * FROM tasks WHERE json_extract(args, '$.artist') = ? ORDER BY id DESC", (name,))]  # fmt: skip
            a["decode_stops"] = queue.decode_stops(settings, name)
            return a
        finally:
            c.close()

    @app.post("/api/v1/artists/{name}/run")
    def api_run(name: str, body: RunBody, request: Request) -> dict:
        c = conn()
        try:
            if c.execute("SELECT 1 FROM artists WHERE name = ?", (name,)).fetchone() is None:
                raise HTTPException(404, "no such artist: scan the root first")
            opts = {k: True for k in ("plan", "accept_decode", "as_is") if getattr(body, k)}
            try:
                return {"task": artist_task.queue(c, name, who=who(request), **opts)}
            except ValueError as e:
                raise HTTPException(409, str(e)) from None
        finally:
            c.close()

    @app.get("/api/v1/tasks/{task_id}")
    def api_task(task_id: int) -> dict:
        c = conn()
        try:
            t = artist_task.summary(c, task_id)
            if not t:
                raise HTTPException(404, "no such task")
            if t["kind"] == "artist":
                t["log"] = queue.log_tail(settings, t["args"].get("artist", ""), bool(t["args"].get("plan")))
            return t
        finally:
            c.close()

    @app.post("/api/v1/tasks/{task_id}/resume")
    def api_resume(task_id: int, body: ResumeBody, request: Request) -> dict:
        c = conn()
        try:
            t = tasks.get(c, task_id)
            if t is None:
                raise HTTPException(404, "no such task")
            args = {k: True for k in ("accept_decode", "as_is") if getattr(body, k)}
            # a person who accepts the decode list goes on after decode
            skip = "decode" if body.accept_decode and t["step"] == "decode" else None
            if not tasks.resume(c, task_id, who=who(request), args=args, skip=skip):
                raise HTTPException(409, f"task {task_id} is {t['state']}: only a stopped or failed task resumes")
            return {"task": task_id, "skipped": skip}
        finally:
            c.close()

    @app.post("/api/v1/tasks/{task_id}/stop")
    def api_stop(task_id: int, request: Request) -> dict:
        c = conn()
        try:
            if not tasks.request_stop(c, task_id, who=who(request)):
                raise HTTPException(409, "only a queued or running task stops")
            return {"task": task_id}
        finally:
            c.close()

    @app.put("/api/v1/loop")
    def api_loop(body: LoopBody, request: Request) -> dict:
        c = conn()
        try:
            tasks.set_setting(c, "loop", "on" if body.on else "off", who=who(request))
            return {"loop": "on" if body.on else "off"}
        finally:
            c.close()

    @app.post("/api/v1/scan")
    def api_scan(request: Request) -> dict:
        c = conn()
        try:
            if c.execute("SELECT 1 FROM tasks WHERE kind = 'scan' AND state IN ('queued', 'running')").fetchone():
                raise HTTPException(409, "a scan is queued already")
            return {"task": tasks.enqueue(c, "scan", who=who(request))}
        finally:
            c.close()

    # ---- the review
    review_web.register(app, settings, status, who)
    deletes_web.register(app, settings, status, who)
    navidrome_web.register(app, settings, status, who)
    covers_web.register(app, settings, status, who)
    doubles_web.register(app, settings, status, who)
    library_web.register(app, settings, status, who)
    audit_web.register(app, settings, status, who)
    play_web.register(app, settings, status, who)
    cleanup_web.register(app, settings, status, who)
    bring_web.register(app, settings, status, who)
    workflow_web.register(app, settings, status, who)
    spares_web.register(app, settings, status, who)
    releases_web.register(app, settings, status, who)
    swaps_web.register(app, settings, status, who)

    # ---- agent tokens: a person's session only (the guard keeps tokens out)

    @app.get("/settings/tokens", response_class=HTMLResponse, include_in_schema=False)
    def tokens_page(request: Request):
        c = conn()
        try:
            rows = tokens.listing(c)
        finally:
            c.close()
        return TEMPLATES.TemplateResponse(request, "tokens.html", {"tokens": rows, "who": who(request)})

    @app.get("/api/v1/tokens")
    def api_tokens() -> list[dict]:
        c = conn()
        try:
            return tokens.listing(c)
        finally:
            c.close()

    @app.post("/api/v1/tokens")
    def api_token_create(body: TokenBody, request: Request):
        c = conn()
        try:
            try:
                token = tokens.create(c, body.name, body.scope, who=who(request))
            except ValueError as e:
                return refuse(422, "bad-token-request", str(e))
            return {"name": body.name, "scope": body.scope, "token": token,
                    "note": "shown once: keep it in a secret store"}  # fmt: skip
        finally:
            c.close()

    @app.delete("/api/v1/tokens/{name}")
    def api_token_revoke(name: str, request: Request):
        c = conn()
        try:
            if not tokens.revoke(c, name, who=who(request)):
                return refuse(404, "no-such-token", "no live token of that name")
            return {"revoked": name}
        finally:
            c.close()

    return app


class RunBody(BaseModel):
    plan: bool = False
    accept_decode: bool = False
    as_is: bool = False


class ResumeBody(BaseModel):
    accept_decode: bool = False
    as_is: bool = False


class LoopBody(BaseModel):
    on: bool


class TokenBody(BaseModel):
    name: str
    scope: str = "read"


def who(request: Request) -> str:
    """The person (forward auth's header) or the agent token (token:<name>)."""
    return getattr(request.state, "who", "") or request.headers.get("x-authentik-username", "")


def refuse(status: int, rule: str, detail: str) -> JSONResponse:
    return JSONResponse({"detail": detail, "rule": rule}, status_code=status)


def _age(ts: str) -> int | None:
    try:
        return int((datetime.now(UTC) - datetime.fromisoformat(ts)).total_seconds())
    except ValueError:
        return None
