"""The Navidrome page and its API: the scan status and a scan now; the
files Navidrome lists as missing, each with where the move logs say it went
and whether that copy is there; stars and plays on the library folders that
planned deletes would change (the app user's own, see yamlo.navidrome).

Navidrome not configured, or not answering, is said on the page and as a
503 or 502 on the API; nothing here writes to Navidrome but a scan.
"""

from pathlib import Path

from fastapi import FastAPI, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from . import db, navidrome, tasks
from .pipeline import work_dir

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
PAGE_ROWS = 500


class ScanBody(BaseModel):
    full: bool = False


def refuse(status: int, rule: str, detail: str) -> JSONResponse:
    return JSONResponse({"detail": detail, "rule": rule}, status_code=status)


NOT_CONFIGURED = "Navidrome is not configured (YAMLO_NAVIDROME_URL, _USER, _PASSWORD)"


def register(app: FastAPI, settings, status, who) -> None:
    root = str(settings.library_dir) if settings.library_dir else None

    def work() -> str | None:
        return work_dir(settings) if settings.work_dir or settings.music_root else None

    def missing(nd, limit: int) -> dict:
        w = work()
        if w is None:
            m = nd.missing(limit)
            return {**m, "counts": {}, "files": navidrome.match_missing(m["files"], {}, root)}
        return navidrome.missing_report(nd, settings, w, limit)

    def folders() -> list[str]:
        c = db.connect(settings.app_db)
        try:
            return navidrome.planned_folders(c, root)
        finally:
            c.close()

    def waits() -> str:
        c = db.connect(settings.app_db)
        try:
            return tasks.setting(c, navidrome.WAITING)
        finally:
            c.close()

    @app.get("/navidrome", response_class=HTMLResponse, include_in_schema=False)
    def navidrome_page(request: Request):
        ctx: dict = {"who": who(request), "configured": navidrome.configured(settings), "error": "", "scan": None,
                     "waits": waits(), "server": None, "missing": None, "notes": [], "rows": PAGE_ROWS}  # fmt: skip
        nd = navidrome.from_settings(settings)
        if nd is not None:
            try:
                ctx["server"] = nd.ping()
                ctx["scan"] = nd.scan_status()
                ctx["missing"] = missing(nd, navidrome.MISSING_MAX)
                ctx["notes"] = navidrome.annotations(nd, folders(), root)
            except navidrome.NavidromeError as e:
                ctx["error"] = str(e)
        return TEMPLATES.TemplateResponse(request, "navidrome.html", ctx)

    @app.get("/api/v1/navidrome/scan")
    def api_scan_status():
        nd = navidrome.from_settings(settings)
        if nd is None:
            return refuse(503, "navidrome-not-configured", NOT_CONFIGURED)
        try:
            return {"server": nd.ping(), "scan": nd.scan_status()}
        except navidrome.NavidromeError as e:
            return refuse(502, "navidrome-error", str(e))

    @app.post("/api/v1/navidrome/scan")
    def api_scan(request: Request, body: ScanBody | None = None):
        nd = navidrome.from_settings(settings)
        if nd is None:
            return refuse(503, "navidrome-not-configured", NOT_CONFIGURED)
        full = bool(body and body.full)
        c = db.connect(settings.app_db)
        try:
            scan = navidrome.ask_scan(c, nd, full, who(request))
            tasks.event(c, "navidrome scan", who(request), full=full, waits=scan["waits"])
        except navidrome.NavidromeError as e:
            return refuse(502, "navidrome-error", str(e))
        finally:
            c.close()
        return {"scan": scan, "full": full}

    @app.get("/api/v1/navidrome/missing")
    def api_missing(limit: int = navidrome.MISSING_MAX):
        nd = navidrome.from_settings(settings)
        if nd is None:
            return refuse(503, "navidrome-not-configured", NOT_CONFIGURED)
        try:
            return missing(nd, max(1, min(limit, navidrome.MISSING_MAX)))
        except navidrome.NavidromeError as e:
            return refuse(502, "navidrome-error", str(e))

    @app.get("/api/v1/navidrome/annotations")
    def api_annotations(folder: list[str] = Query(default=[])):  # noqa: B008 -- FastAPI's way
        """Stars, ratings and plays per library folder: the folders given,
        or those of the planned deletes."""
        nd = navidrome.from_settings(settings)
        if nd is None:
            return refuse(503, "navidrome-not-configured", NOT_CONFIGURED)
        try:
            return navidrome.annotations(nd, folder or folders(), root)
        except navidrome.NavidromeError as e:
            return refuse(502, "navidrome-error", str(e))
