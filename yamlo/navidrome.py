"""Navidrome: scans, missing files and annotations, read through its APIs.
yamlo never writes Navidrome's database.

Settings: YAMLO_NAVIDROME_URL, YAMLO_NAVIDROME_USER, YAMLO_NAVIDROME_PASSWORD
(an app user; `startScan` needs an admin). The password goes to that
address only, and errors name a status, a Subsonic error code or an
exception type, never a request: a request carries the password's token.

Two APIs:
- Subsonic (`/rest/<method>`), token auth: salt `s`, `t` = md5(password +
  salt), `u`, `v`, `c`, `f=json`. `ping`, `startScan` (`fullScan=true`
  re-reads every file's tags) and `getScanStatus`.
- Navidrome's own (the web UI's): `POST /auth/login` gives a JWT, sent as
  `X-ND-Authorization: Bearer <jwt>`. `GET /api/song` (filter `path`: a
  prefix of the path under the library) and `GET /api/missing` (the files
  the last scan did not find; Navidrome 0.55 and later). Lists take
  `_start`, `_end`, `_sort`, `_order` and send the total as X-Total-Count.
  A server without `/api/missing` answers 404: "not available".

Stars, ratings and plays are per user: the native API gives the app user's
own. They are a person's only when the app user is that person's account.

Paths: Navidrome keeps a file's path under its library's folder. yamlo maps
it onto its own mount through the library dir (YAMLO_LIBRARY_DIR, the folder
beets lays out and Navidrome scans), or Navidrome's own library path when
that is unset.

A scan after a write: `request_scan(conn)` queues one `navidrome-scan` task,
or returns the one already queued. Navidrome answers `startScan` as usual
while it is scanning, and does nothing: what was written after that scan had
passed would stay unseen. So a request that finds a scan running is kept
(`ask_scan`), and the worker queues it again when that scan is over
(`scan_again`).
"""

import csv
import glob
import hashlib
import json
import os
import secrets
from dataclasses import dataclass, field

import requests

from . import tasks
from .net import Client, NetError

SUBSONIC_VERSION = "1.16.1"
CLIENT = "yamlo"
SCAN_KIND = "navidrome-scan"
WAITING = "navidrome_scan_waiting"  # setting: "", "quick" or "full"
PAGE = 500
MISSING_MAX = 50_000


class NavidromeError(Exception):
    """Navidrome did not answer as asked; the message names only a status,
    an error code or an exception type. `status` is the HTTP status when
    there was one, `code` the Subsonic error code."""

    def __init__(self, message: str, status: int | None = None, code: int | None = None):
        super().__init__(message)
        self.status = status
        self.code = code


def configured(settings) -> bool:
    return bool(settings.navidrome_url and settings.navidrome_user and settings.navidrome_password)


def from_settings(settings, client: Client | None = None) -> "Navidrome | None":
    """A client for the configured server; None when it is not configured."""
    if not configured(settings):
        return None
    return Navidrome(settings.navidrome_url, settings.navidrome_user, settings.navidrome_password,
                     client=client or Client(settings.user_agent, intervals={}, attempts=2, backoff=1.0,
                                             timeout=30.0))  # fmt: skip


@dataclass
class Navidrome:
    url: str
    user: str
    password: str = field(repr=False)
    client: Client | None = None

    def __post_init__(self) -> None:
        self.url = self.url.rstrip("/")
        if self.client is None:
            self.client = Client(CLIENT, intervals={}, attempts=2, backoff=1.0, timeout=30.0)
        self._jwt: str | None = None

    # ---- Subsonic

    def auth_params(self, salt: str | None = None) -> dict[str, str]:
        salt = salt or secrets.token_hex(8)
        token = hashlib.md5((self.password + salt).encode("utf-8")).hexdigest()
        return {"u": self.user, "t": token, "s": salt, "v": SUBSONIC_VERSION, "c": CLIENT, "f": "json"}

    def subsonic(self, method: str, **params) -> dict:
        """The `subsonic-response` of a call whose status is ok."""
        try:
            r = self.client.get(f"{self.url}/rest/{method}", params={**self.auth_params(), **params})
        except NetError as e:
            raise NavidromeError(f"subsonic {method}: {e}", status=e.status) from None
        if r is None:
            raise NavidromeError(f"subsonic {method}: HTTP 404", status=404)
        try:
            body = r.json()["subsonic-response"]
        except (ValueError, KeyError, TypeError):
            raise NavidromeError(f"subsonic {method}: not a Subsonic answer") from None
        if body.get("status") != "ok":
            code = (body.get("error") or {}).get("code")
            raise NavidromeError(f"subsonic {method}: error {code}", code=code)
        return body

    def ping(self) -> dict:
        b = self.subsonic("ping")
        return {"api": b.get("version", ""), "server": b.get("type", ""), "server_version": b.get("serverVersion", "")}

    def scan_status(self) -> dict:
        return scan_view(self.subsonic("getScanStatus"))

    def start_scan(self, full: bool = False) -> dict:
        return scan_view(self.subsonic("startScan", **({"fullScan": "true"} if full else {})))

    # ---- the native API

    def login(self) -> str:
        try:
            r = self.client.session.post(f"{self.url}/auth/login", json={"username": self.user,
                                         "password": self.password}, timeout=self.client.timeout)  # fmt: skip
        except requests.RequestException as e:
            raise NavidromeError(f"native login: {type(e).__name__}") from None
        if r.status_code != 200:
            raise NavidromeError(f"native login: HTTP {r.status_code}", status=r.status_code)
        try:
            self._jwt = r.json()["token"]
        except (ValueError, KeyError, TypeError):
            raise NavidromeError("native login: no token in the answer") from None
        return self._jwt

    def native(self, path: str, params: dict | None = None) -> tuple[list | dict | None, int | None]:
        """(body, X-Total-Count) of `GET <url><path>`; (None, None) for a 404
        (the server has no such route). A 401 logs in again, once."""
        for attempt in (1, 2):
            if self._jwt is None:
                self.login()
            try:
                r = self.client.get(f"{self.url}{path}", params=params,
                                    headers={"X-ND-Authorization": f"Bearer {self._jwt}"})  # fmt: skip
            except NetError as e:
                if e.status == 401 and attempt == 1:
                    self._jwt = None
                    continue
                raise NavidromeError(f"native {path}: {e}", status=e.status) from None
            if r is None:
                return None, None
            try:
                body = r.json()
            except ValueError:
                raise NavidromeError(f"native {path}: not JSON") from None
            total = r.headers.get("X-Total-Count")
            return body, int(total) if total and total.isdigit() else None
        raise NavidromeError(f"native {path}: HTTP 401", status=401)  # pragma: no cover

    def _all(self, path: str, params: dict, limit: int) -> tuple[list[dict] | None, int]:
        """Every row of a list route, a page at a time, up to `limit`; (None,
        0) when the server has no such route."""
        out: list[dict] = []
        total = None
        while len(out) < limit:
            start = len(out)
            end = min(start + PAGE, limit)
            body, n = self.native(path, {**params, "_start": start, "_end": end})
            if body is None:
                return None, 0
            if not isinstance(body, list):
                raise NavidromeError(f"native {path}: not a list")
            out += body
            total = n if n is not None else total
            if len(body) < end - start or (total is not None and len(out) >= total):
                break
        return out, total if total is not None else len(out)

    def missing(self, limit: int = MISSING_MAX) -> dict:
        """{"available", "reason", "total", "files"}: the files Navidrome's
        last scan did not find. Not available: a server without the route
        (404), or one that refuses the app user (403)."""
        try:
            files, total = self._all("/api/missing", {"_sort": "path", "_order": "ASC"}, limit)
        except NavidromeError as e:
            if e.status == 403:
                return {"available": False, "reason": "the app user may not list missing files", "total": 0,
                        "files": []}  # fmt: skip
            raise
        if files is None:
            return {"available": False, "reason": "this Navidrome has no missing-files API", "total": 0, "files": []}
        return {"available": True, "reason": "", "total": total, "files": files}

    def songs_under(self, folder: str, limit: int = 5000) -> list[dict] | None:
        """Navidrome's songs whose path (under the library) starts with
        `folder/`; None when the server has no such route."""
        prefix = folder.strip("/") + "/"
        songs, _ = self._all("/api/song", {"path": prefix, "_sort": "path", "_order": "ASC"}, limit)
        return songs


def scan_view(body: dict) -> dict:
    s = body.get("scanStatus") or {}
    return {"scanning": bool(s.get("scanning")), "count": s.get("count"), "folders": s.get("folderCount"),
            "last_scan": s.get("lastScan") or "", "type": s.get("scanType") or "", "error": s.get("error") or "",
            "elapsed": s.get("elapsedTime")}  # fmt: skip


# ---- missing files against the move logs


def move_logs(work_dir: str) -> list[str]:
    """Every move log in the work dir: <work>/<artist>/beets/moves.tsv (the
    intake's in <work>/_intake/beets/)."""
    return sorted(glob.glob(os.path.join(glob.escape(work_dir), "*", "beets", "moves.tsv")))


def read_moves(work_dir: str, logs: list[str] | None = None) -> dict[str, dict]:
    """{source path: {"to", "at", "event", "log"}} over every move log (the
    work dir's, or `logs`: the re-matches' and older tools' too); a later row
    for the same source wins."""
    from .compare import _label

    out: dict[str, dict] = {}
    for path in move_logs(work_dir) if logs is None else logs:
        owner = _label(path)
        with open(path, encoding="utf-8", errors="replace", newline="") as fh:
            for row in csv.reader(fh, delimiter="\t"):
                if len(row) >= 4 and row[2]:
                    out[row[2]] = {"to": row[3], "at": row[0], "event": row[1], "log": owner}
    return out


def read_folder_moves(work_dir: str) -> list[dict]:
    """Whole album folders moved to the doubles quarantine: [{"from", "to",
    "at"}] from <work>/doubles/quarantined.tsv, the longest source first."""
    path = os.path.join(work_dir, "doubles", "quarantined.tsv")
    out = []
    if os.path.exists(path):
        with open(path, encoding="utf-8", errors="replace", newline="") as fh:
            for row in csv.reader(fh, delimiter="\t"):
                if len(row) >= 4 and row[1] == "album" and row[2]:
                    out.append({"from": row[2].rstrip("/"), "to": row[3].rstrip("/"), "at": row[0]})
    return sorted(out, key=lambda m: -len(m["from"]))


def _title(name: str) -> str:
    """A track file's name without its "01-02 " number."""
    head, _, rest = name.partition(" ")
    return rest if rest and head.replace("-", "").isdigit() else ""


def same_title(path: str, listing: dict[str, list[str]]) -> str:
    """Another file in the same folder with the same title and a different
    number (a later import of the release numbered its tracks anew), or "".
    """
    folder, name = os.path.split(path)
    title = _title(name)
    if not title:
        return ""
    if folder not in listing:
        try:
            listing[folder] = sorted(os.listdir(folder))
        except OSError:
            listing[folder] = []
    for f in listing[folder]:
        if f != name and _title(f) == title:
            return os.path.join(folder, f)
    return ""


def local_path(f: dict, root: str | None) -> str:
    """A Navidrome file's path on yamlo's mount."""
    base = root or f.get("libraryPath") or ""
    return os.path.join(base, f.get("path", "")) if base else f.get("path", "")


def match_missing(files: list[dict], moves: dict[str, dict], root: str | None,
                  folder_moves: list[dict] | None = None) -> list[dict]:  # fmt: skip
    """Each missing file with where it went, and whether that copy is there
    now: the move logs (followed through later moves), then a quarantined
    album folder, then the same title under a new number in its folder."""
    out, listing = [], {}
    for f in files:
        old = local_path(f, root)
        hop, seen, last = moves.get(old), {old}, None
        while hop is not None and hop["to"] not in seen:
            last = hop
            seen.add(hop["to"])
            hop = moves.get(hop["to"])
        to = last["to"] if last else ""
        exists = bool(to) and os.path.exists(to)
        state = ("moved" if exists else "moved, the new copy is gone") if to else "not in a move log"
        where = to or old
        fm = next((m for m in folder_moves or () if where.startswith(m["from"] + "/")), None)
        if fm is not None:
            to = fm["to"] + where[len(fm["from"]) :]
            exists = os.path.exists(to)
            state = "quarantined" if exists else "quarantined, then deleted"
            last = {"to": to, "at": fm["at"], "log": "doubles quarantine"}
            seen.add(to)
        elif not last:
            twin = same_title(old, listing)
            if twin:
                to, exists, state = twin, True, "re-imported under a new number"
        out.append({"id": f.get("id", ""), "path": old, "title": f.get("title", ""), "artist": f.get("artist", ""),
                    "album": f.get("album", ""), "album_artist": f.get("albumArtist", ""), "moved_to": to,
                    "moved_at": last["at"] if last else "", "log": last["log"] if last else "", "hops": len(seen) - 1,
                    "exists": exists, "state": state})  # fmt: skip
    return out


def missing_report(nd: "Navidrome", settings, work_dir: str, limit: int = MISSING_MAX) -> dict:
    """Navidrome's missing files, matched: {"available", "reason", "total",
    "counts", "files"}."""
    m = nd.missing(limit)
    if not m["available"]:
        return {**m, "counts": {}}
    root = str(settings.library_dir) if settings.library_dir else None
    logs = move_logs(work_dir) + sorted(glob.glob(os.path.join(glob.escape(work_dir), "rematch", "*", "moves.tsv")))
    logs += sorted(glob.glob(os.path.join(glob.escape(work_dir), "splits", "moves.tsv")))
    for pattern in getattr(settings, "move_logs", ()) or ():
        logs += sorted(glob.glob(pattern))
    rows = match_missing(m["files"], read_moves(work_dir, logs), root, read_folder_moves(work_dir))
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["state"]] = counts.get(r["state"], 0) + 1
    return {"available": True, "reason": "", "total": m["total"], "counts": counts, "files": rows}


# ---- stars and plays on folders about to move


def annotations(nd: "Navidrome", folders: list[str], root: str | None) -> list[dict]:
    """For each folder (a path on yamlo's mount, under the library): its
    songs in Navidrome and those the app user starred, rated or played."""
    out = []
    for folder in folders:
        rel = os.path.relpath(folder, root) if root else folder
        if rel.startswith(".."):
            out.append({"folder": folder, "error": "not under the library"})
            continue
        songs = nd.songs_under(rel)
        if songs is None:
            out.append({"folder": folder, "error": "this Navidrome has no song API"})
            continue
        marked = [s for s in songs if s.get("starred") or s.get("playCount") or s.get("rating")]
        tracks = [{"title": s.get("title", ""), "path": s.get("path", ""), "plays": s.get("playCount", 0),
                   "starred": bool(s.get("starred")), "rating": s.get("rating", 0)} for s in marked]  # fmt: skip
        out.append({"folder": folder, "songs": len(songs), "starred": sum(bool(s.get("starred")) for s in songs),
                    "plays": sum(int(s.get("playCount") or 0) for s in songs),
                    "rated": sum(bool(s.get("rating")) for s in songs), "tracks": tracks})  # fmt: skip
    return out


def planned_folders(conn, root: str | None, limit: int = 50) -> list[str]:
    """The library folders that planned deletes would change: beets rows'
    album folders and the folders of listed files, under the library."""
    found: list[str] = []
    for row in conn.execute("SELECT plan FROM deletes WHERE state = 'planned' ORDER BY id"):
        plan = json.loads(row["plan"] or "{}")
        paths = [r.get("path", "") for r in plan.get("rows", [])]
        paths += [os.path.dirname(f.get("path", "")) for f in plan.get("files", [])]
        for p in paths:
            if p and (root is None or (p + os.sep).startswith(root.rstrip(os.sep) + os.sep)) and p not in found:
                found.append(p)
            if len(found) >= limit:
                return found
    return found


# ---- the scan task


def request_scan(conn, settings=None, full: bool = False, who: str = "") -> int | None:
    """A Navidrome scan after a write: the queued `navidrome-scan` task (made
    full when asked), or a new one. None when the settings say Navidrome is
    not configured."""
    if settings is not None and not configured(settings):
        return None
    row = conn.execute("SELECT id, args FROM tasks WHERE kind = ? AND state = 'queued' ORDER BY id LIMIT 1",
                       (SCAN_KIND,)).fetchone()  # fmt: skip
    if row is not None:
        args = json.loads(row["args"] or "{}")
        if full and not args.get("full"):
            conn.execute("UPDATE tasks SET args = ? WHERE id = ?", (json.dumps({**args, "full": True}), row["id"]))
        return int(row["id"])
    return tasks.enqueue(conn, SCAN_KIND, {"full": True} if full else {}, who=who)


def ask_scan(conn, nd: "Navidrome", full: bool = False, who: str = "") -> dict:
    """A scan now; while another runs, one after it (`waits`)."""
    now = nd.scan_status()
    if not now["scanning"]:
        return {**nd.start_scan(full), "waits": False}
    if tasks.setting(conn, WAITING) != "full":  # a full one stays one
        tasks.set_setting(conn, WAITING, "full" if full else "quick", who)
    return {**now, "waits": True}


def scan_again(conn, settings) -> int | None:
    """The kept request as a task, once Navidrome has no scan running."""
    waiting = tasks.setting(conn, WAITING)
    nd = from_settings(settings) if waiting else None
    if nd is None or nd.scan_status()["scanning"]:
        return None
    tasks.set_setting(conn, WAITING, "", "worker")
    return request_scan(conn, settings, full=waiting == "full", who="after the scan before it")


def step_scan(run: tasks.Run) -> dict:
    nd = from_settings(run.settings)
    if nd is None:
        return {"skipped": "Navidrome is not configured"}
    try:
        return ask_scan(run.conn, nd, bool(run.args.get("full")), run.task["who"])
    except NavidromeError as e:
        raise tasks.Stopped(str(e)) from None


tasks.kind(SCAN_KIND, [("scan", step_scan)])
