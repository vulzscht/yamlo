"""The web side: one status page and its JSON twin. Read-only in phase 0.

The OpenAPI document is served at /api/v1/openapi.json; every page's data
has an API route, so an agent can read what a person sees."""

from datetime import UTC, datetime
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, PlainTextResponse
from fastapi.templating import Jinja2Templates

from . import __version__, db, library, tasks
from .settings import Settings
from .settings import load as load_settings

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
        finally:
            conn.close()
        return {
            "version": __version__,
            "time": db.now(),
            "library": {"ok": lib.ok, "albums": lib.albums, "items": lib.items, "error": lib.error},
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

    return app


def _age(ts: str) -> int | None:
    try:
        return int((datetime.now(UTC) - datetime.fromisoformat(ts)).total_seconds())
    except ValueError:
        return None
