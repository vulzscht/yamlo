"""The Review page and its JSON API: the cards (album folders the tagger did
not take), their verdicts and candidates, a person's pick, and the tasks
that act on them (identify, import the picks, undo, reimport).

Conventions (as the rest of /api/v1):
- a card carries a `version`; a write sends it back as `If-Match` and gets
  409 (rule `version-changed`, with the current version) when the card
  changed since it was read;
- a write takes `dry_run=true` and then says what it would do, writing
  nothing;
- a request that creates a task takes an `Idempotency-Key`: the same key
  again returns the same task;
- a refusal is JSON {"detail", "rule"}; the rule names what refused it.

The page reads the same functions as the API. It lists the artists first,
those with nothing left to do only when asked; one artist's cards come a
page at a time (a disc set counts once), so the page stays fast with
thousands of cards. An artist's later runs ("Name (2)") count as the artist:
`artist=Name` takes the cards of every run, `artist=Name (2)` those of one.

Scans: `/api/v1/albums/{id}/scans/{path}` serves an image file under that
card's folder and nothing else: the real path must stay inside the folder's
real path (a symlink out is refused), and the extension must be an image's.
"""

import json
import os
import re
from collections import Counter, defaultdict
from pathlib import Path

from fastapi import FastAPI, Header, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from . import cards as parked_cards
from . import db, picks, review, tasks
from .identify import task as identify_task
from .identify.artist_first import disc_set
from .review import Refused
from .text import IMAGE_EXTS, SKIP_DIRS, ext_of
from .wholes import review as wholes

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

PAGE = 20  # cards per page of one artist (a disc set counts once)
SCANS_SHOWN = 24
LATER_RUN = re.compile(r"(.+) \((\d+)\)", re.S)  # the folder of a later run (bring.folder_for)
# the page's groups of statuses; `picked` is a person's pick, `auto` the
# identification's
GROUPS = {
    "todo": ("waiting", "failed"),
    "picked": ("picked",),
    "auto": ("picked",),
    "done": ("imported", "problems", "double", "gone", "skipped"),
}
VERDICTS = ("auto", "album", "not-found", "no-artist", "none")
IMAGE_TYPES = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "gif": "image/gif",
               "bmp": "image/bmp", "tif": "image/tiff", "tiff": "image/tiff", "webp": "image/webp"}  # fmt: skip
SHOWN_INLINE = ("jpg", "jpeg", "png", "gif", "webp", "bmp")
CARD_SQL = """SELECT a.*, p.kind AS p_kind, p.value AS p_value, p.auto AS p_auto, p.summary AS p_summary,
                     p.who AS p_who, p.at AS p_at
              FROM albums a LEFT JOIN picks p ON p.album_id = a.id"""
FROM = " FROM albums a LEFT JOIN picks p ON p.album_id = a.id"
TASK_KINDS = ("identify", picks.KIND, "undo", "reimport", wholes.CUT)


def connect(path) -> object:
    conn = db.connect(path)
    # case-blind search beyond ASCII (SQLite's LIKE and lower() are ASCII only)
    conn.create_function("ci", 1, lambda s: (s or "").casefold(), deterministic=True)
    return conn


# --- reading ---------------------------------------------------------------------------------------


def artist_names(conn) -> dict[str, str]:
    """The artist of each artist folder that has cards. "Name (2)" is a later
    run of "Name" when yamlo knows an artist of that name; without one, the
    number is the artist's own."""
    folders = [r[0] for r in conn.execute("SELECT DISTINCT artist_folder FROM albums ORDER BY 1")]
    known = {*folders, *(r[0] for r in conn.execute("SELECT name FROM artists"))}

    def artist(name: str) -> str:
        m = LATER_RUN.fullmatch(name)
        return artist(m[1]) if m and int(m[2]) > 1 and m[1] in known else name

    return {f: artist(f) for f in folders}


def folders_of(conn, artist: str | None) -> list[str] | None:
    """The artist folders an `artist` filter means: every run of the artist,
    or the one run it names. None: no filter."""
    if artist is None:
        return None
    return [f for f, a in artist_names(conn).items() if a == artist] or [artist]


def where(status: str | None = None, group: str | None = None, folders: list[str] | None = None, q: str | None = None,
          kind: str | None = None) -> tuple[str, list]:  # fmt: skip
    """The WHERE clause of a card query (aliases a: albums, p: picks)."""
    w: list[str] = []
    p: list = []
    sts = [s.strip() for s in (status or "").split(",") if s.strip()]
    if sts:
        w.append(f"a.status IN ({','.join('?' * len(sts))})")
        p += sts
    if group:
        if group not in GROUPS:
            raise Refused("bad-filter", f"group is one of {', '.join(GROUPS)}", 422)
        w.append(f"a.status IN ({','.join('?' * len(GROUPS[group]))})")
        p += GROUPS[group]
        if group in ("picked", "auto"):
            w.append("COALESCE(p.auto, 0) = ?")
            p.append(1 if group == "auto" else 0)
    if folders is not None:
        w.append(f"a.artist_folder IN ({','.join('?' * len(folders))})")
        p += folders
    if q and q.strip():
        w.append("instr(ci(a.artist_folder || ' ' || a.rel || ' ' || a.name || ' ' || a.folder), ?) > 0")
        p.append(q.strip().casefold())
    if kind:
        if kind not in VERDICTS:
            raise Refused("bad-filter", f"kind is one of {', '.join(VERDICTS)}", 422)
        if kind == "none":
            w.append("json_extract(a.verdict, '$.kind') IS NULL")
        else:
            w.append("json_extract(a.verdict, '$.kind') = ?")
            p.append(kind)
    return (" WHERE " + " AND ".join(w)) if w else "", p


def group_of(status: str, auto) -> str:
    if status == "picked":
        return "auto" if auto else "picked"
    return next((g for g, sts in GROUPS.items() if status in sts and g not in ("picked", "auto")), status)


def release_url(kind: str, value: str) -> str:
    if kind == "release":
        return f"https://musicbrainz.org/release/{value}"
    if kind == "discogs":
        return f"https://www.discogs.com/release/{value}"
    if kind == "bandcamp":
        return value
    return ""


def split_release(rid: str) -> tuple[str, str]:
    """A verdict's release ("<mbid>" or "discogs:<id>") as (kind, value)."""
    return ("discogs", rid.split(":", 1)[1]) if rid.startswith("discogs:") else ("release", rid)


def pick_of(r) -> dict | None:
    if not r["p_kind"]:
        return None
    return {"kind": r["p_kind"], "value": r["p_value"], "auto": bool(r["p_auto"]), "summary": r["p_summary"],
            "who": r["p_who"], "at": r["p_at"], "url": release_url(r["p_kind"], r["p_value"])}  # fmt: skip


def summary(r) -> dict:
    """A card as the list shows it."""
    v = json.loads(r["verdict"] or "{}")
    return {
        "id": r["id"], "folder": r["folder"], "rel": r["rel"], "artist_folder": r["artist_folder"],
        "name": r["name"], "status": r["status"], "group": group_of(r["status"], r["p_auto"]),
        "version": r["version"], "updated": r["updated"],
        "verdict": {"kind": v.get("kind"), "reason": v.get("reason", ""), "release": v.get("release")},
        "pick": pick_of(r),
    }  # fmt: skip


def _ev_text(m: dict) -> str:
    how = {"catno": "cat. no.", "barcode": "barcode", "disc id": "Disc ID"}.get(m.get("how"), m.get("how") or "")
    return f"{how} {m.get('text') or ''}".strip()


def candidate(c, pick: dict | None) -> dict:
    """A candidate with what the page shows of it: the release's fields, how
    well it matches, the evidence as badges, its link, and the pick it makes."""
    f, e = json.loads(c["fields"] or "{}"), json.loads(c["evidence"] or "{}")
    kind = "discogs" if c["source"] == "discogs" else "release"
    out = {"source": c["source"], "release_id": c["release_id"], "rank": c["rank"], "kind": kind,
           "value": c["release_id"], "fields": f, "evidence": e, "badges": [], "notes": [],
           "url": f.get("url") or release_url(kind, c["release_id"])}  # fmt: skip
    b = out["badges"]
    if c["source"] == "beets":
        mediums = f.get("mediums") or 1
        out.update(title=f.get("album") or "", year=f.get("year") or "", country=f.get("country") or "",
                   label=f.get("label") or "", catno=f.get("catno") or "",
                   media=(f.get("media") or "") + (f" ×{mediums}" if mediums > 1 else ""),
                   tracks=f.get("tracks"), missing=f.get("missing") or 0, extra=f.get("extra") or 0,
                   pct=f.get("pct"), match=f"{f['pct']:.1f}%" if isinstance(f.get("pct"), int | float) else "",
                   barcode=f.get("barcode") or "")  # fmt: skip
        if f.get("disambig"):
            out["notes"].append(f["disambig"])
        if e.get("name_match"):
            b.append(("ok", f"matches {e['name_match'].get('on', 'a name')} ({_ev_text(e['name_match'])})"))
        if e.get("scan_match"):
            b.append(("ok", f"matches the scan ({_ev_text(e['scan_match'])})"))
        if e.get("name_fit"):
            b.append(("fit", "folder name: " + ", ".join(map(str, e["name_fit"]))))
        lib = e.get("in_library") or []
        if lib:
            up = all(x.get("upgrade") for x in lib if isinstance(x, dict))
            b.append(("ok", "an upgrade of the library's copy") if up else ("bad", "in the library already"))
        if e.get("found_by"):
            out["notes"].append(f"found by a {e['found_by']}")
    else:
        n, total = e.get("n") or 0, e.get("tracks") or f.get("tracks") or 0
        lens, titles = e.get("lens") or 0, e.get("titles") or 0
        out.update(title=f.get("title") or f.get("album") or "", year=f.get("year") or "",
                   country=f.get("country") or "", label=", ".join(f.get("labels") or []),
                   catno=", ".join(f.get("catnos") or []), media=f.get("format") or "", tracks=total,
                   missing=max(0, total - n) if n else 0, extra=max(0, n - total) if total else 0,
                   pct=round(100 * lens / max(n, total)) if n and total else None,
                   match=f"{lens}/{n} lengths · {titles}/{n} titles" if n else "",
                   barcode=f.get("barcode") or "")  # fmt: skip
        for x in e.get("exact") or []:
            b.append(("ok", str(x)))
        if e.get("year_ok"):
            b.append(("fit", "the edition's year"))
        if n and e.get("count_ok") is False:
            b.append(("warn", "track count differs"))
        out["notes"] += [str(x) for x in e.get("notes") or []]
    out["chosen"] = bool(pick and pick["kind"] == kind and pick["value"] == c["release_id"])
    out["summary"] = " · ".join(str(x) for x in (out["title"], out["year"], out["country"], out["label"],
                                                 out["catno"]) if x)  # fmt: skip
    return out


def candidates(conn, aid: str, pick: dict | None) -> list[dict]:
    """Ranked: the identification's (MusicBrainz and Discogs, one ranking),
    then the tagger's."""
    rows = conn.execute(
        "SELECT * FROM candidates WHERE album_id = ? ORDER BY source = 'beets', rank, source", (aid,)
    ).fetchall()
    return [candidate(c, pick) for c in rows]


def scan_list(folder: str, limit: int = SCANS_SHOWN) -> tuple[list[dict], int]:
    """The image files under the card's folder (name order), at most `limit`,
    and how many there are."""
    out, total = [], 0
    if not os.path.isdir(folder):
        return [], 0
    for dp, dns, fns in os.walk(folder):
        dns[:] = sorted(d for d in dns if d not in SKIP_DIRS and not d.startswith((".", "@")))
        for f in sorted(fns):
            if ext_of(f) in IMAGE_EXTS and not f.startswith("."):
                total += 1
                if len(out) < limit:
                    rel = os.path.relpath(os.path.join(dp, f), folder)
                    out.append({"path": rel, "inline": ext_of(f) in SHOWN_INLINE})
    return out, total


def size_text(mb) -> str:
    if not isinstance(mb, int | float):
        return ""
    return f"{mb / 1000:.1f} GB" if mb >= 1000 else f"{mb:.0f} MB"


def verdict_view(v: dict) -> dict:
    kind = v.get("kind") or ("earlier" if v.get("source") == "collect" else "none")
    out = {"kind": kind, "reason": v.get("reason") or "", "links": v.get("links") or [], "album": v.get("album"),
           "artist": v.get("artist"), "artist_why": v.get("artist_why") or "", "at": v.get("at"),
           "release": None, "box_pick": None, "earlier": None}  # fmt: skip
    if v.get("release"):
        k, val = split_release(v["release"])
        out["release"] = {"kind": k, "value": val, "url": release_url(k, val)}
    if v.get("box_pick"):
        k, val = split_release(v["box_pick"])
        out["box_pick"] = {"kind": k, "value": val, "url": release_url(k, val)}
    collect = v if v.get("source") == "collect" else (v.get("collect") or {})
    ap = collect.get("auto_pick") if isinstance(collect, dict) else None
    if isinstance(ap, dict) and ap.get("mbid"):
        k, val = split_release(str(ap["mbid"]))
        out["earlier"] = {"kind": k, "value": val, "url": release_url(k, val), "why": ap.get("why") or ""}
    return out


def siblings(conn, r) -> list[dict]:
    """The card's disc set: every card of its artist in disc folders under
    the same parent (itself included); [] when it is not a disc folder."""
    parent = disc_set(r["folder"])
    if parent is None:
        return []
    rows = conn.execute(
        "SELECT id, name, folder, status, version FROM albums WHERE artist_folder = ? AND substr(folder, 1, ?) = ?"
        " ORDER BY folder",
        (r["artist_folder"], len(parent) + 1, parent + os.sep),
    ).fetchall()
    return [dict(x) for x in rows if disc_set(x["folder"]) == parent]


def open_tasks(conn) -> dict[str, list[dict]]:
    """Queued and running tasks that name cards: card id -> tasks."""
    out: dict[str, list[dict]] = defaultdict(list)
    marks = ",".join("?" * len(TASK_KINDS))
    sql = f"SELECT id, kind, state, args FROM tasks WHERE state IN ('queued', 'running') AND kind IN ({marks})"
    for t in conn.execute(sql, TASK_KINDS):
        a = json.loads(t["args"] or "{}")
        for i in a.get("albums") or ([a["album"]] if a.get("album") else []):
            out[str(i)].append({"id": t["id"], "kind": t["kind"], "state": t["state"]})
    return out


def card(conn, r, scans: bool = True, busy: dict | None = None) -> dict:
    """Everything about one card."""
    d = summary(r)
    facts = json.loads(r["facts"] or "{}")
    verdict = json.loads(r["verdict"] or "{}")
    d["facts"], d["verdict"] = facts, verdict
    d["view"] = verdict_view(verdict)
    d["size"] = size_text(facts.get("size_mb"))
    d["candidates"] = candidates(conn, r["id"], d["pick"])
    d["results"] = [dict(x) for x in conn.execute("SELECT * FROM results WHERE album_id = ? ORDER BY id", (r["id"],))]
    d["set"] = siblings(conn, r)
    d["scans"], d["scans_total"] = scan_list(r["folder"]) if scans else ([], 0)
    d["tasks"] = (busy if busy is not None else open_tasks(conn)).get(r["id"], [])
    return d


def counts(conn, where_sql: str, params: list) -> dict:
    """Cards by status and by the page's groups, for one filter."""
    by_status: Counter = Counter()
    by_group: Counter = Counter()
    sql = f"SELECT a.status, COALESCE(p.auto, 0) AS auto, COUNT(*) AS n{FROM}{where_sql} GROUP BY 1, 2"
    for r in conn.execute(sql, params):
        by_status[r["status"]] += r["n"]
        by_group[group_of(r["status"], r["auto"])] += r["n"]
    return {"total": sum(by_status.values()), "status": dict(sorted(by_status.items())),
            "groups": {g: by_group.get(g, 0) for g in GROUPS}}  # fmt: skip


def artists(conn, group: str | None = None, kind: str | None = None, q: str | None = None) -> list[dict]:
    """Artists with cards (those with a card in the filter), each with its
    folders and its counts over all its cards. `open`: the cards that still
    need something, a choice or the import."""
    names = artist_names(conn)
    w, p = where(group=group, q=q, kind=kind)
    keep = None
    if w:
        keep = {names[r[0]] for r in conn.execute(f"SELECT DISTINCT a.artist_folder{FROM}{w}", p)}
    by: dict[str, dict] = {}
    sql = f"SELECT a.artist_folder, a.status, COALESCE(p.auto, 0) AS auto, COUNT(*) AS n{FROM} GROUP BY 1, 2, 3"
    for r in conn.execute(sql):
        name = names[r["artist_folder"]]
        if keep is not None and name not in keep:
            continue
        a = by.setdefault(name, {"artist": name, "folders": [], "total": 0, "open": 0, "status": {},
                                 **{g: 0 for g in GROUPS}})  # fmt: skip
        if r["artist_folder"] not in a["folders"]:
            a["folders"].append(r["artist_folder"])
        a["total"] += r["n"]
        a["status"][r["status"]] = a["status"].get(r["status"], 0) + r["n"]
        g = group_of(r["status"], r["auto"])
        if g in GROUPS:
            a[g] += r["n"]
        if g != "done":
            a["open"] += r["n"]
    return sorted(by.values(), key=lambda a: a["artist"].casefold())


def units(rows: list) -> list[list]:
    """Rows in folder order, the disc folders of one set together."""
    out: list[list] = []
    last = None
    for r in rows:
        parent = disc_set(r["folder"])
        if parent is not None and parent == last and out:
            out[-1].append(r)
        else:
            out.append([r])
        last = parent
    return out


def page_of(conn, w: str, p: list, page: int) -> tuple[list[list[dict]], int]:
    """One page of cards for a filter, as units (a disc set is one unit),
    and the number of pages."""
    names = artist_names(conn)
    rows = conn.execute(f"SELECT a.id, a.folder, a.artist_folder{FROM}{w}", p).fetchall()
    us = units(sorted(rows, key=lambda r: (names[r["artist_folder"]], r["artist_folder"], r["folder"])))
    pages = max(1, -(-len(us) // PAGE))
    page = min(max(page, 1), pages)
    mine = us[(page - 1) * PAGE : page * PAGE]
    ids = [r["id"] for u in mine for r in u]
    full = {}
    busy = open_tasks(conn)
    for i in range(0, len(ids), 500):
        chunk = ids[i : i + 500]
        for r in conn.execute(f"{CARD_SQL} WHERE a.id IN ({','.join('?' * len(chunk))})", chunk):
            full[r["id"]] = card(conn, r, busy=busy)
    return [[full[r["id"]] for r in u if r["id"] in full] for u in mine], pages


def read_card(conn, aid: str):
    r = conn.execute(f"{CARD_SQL} WHERE a.id = ?", (aid,)).fetchone()
    if r is None:
        raise Refused("no-such-card", f"no card {aid}", 404)
    return r


def if_match(value: str | None) -> int:
    """The version a write was made against (If-Match: 3, "3" or W/"3")."""
    if value is None:
        raise Refused("if-match-required", "send If-Match with the card's version", 428)
    v = value.strip().removeprefix("W/").strip('"')
    if not v.isdigit():
        raise Refused("if-match-required", "If-Match is not a card version", 400)
    return int(v)


def idempotent(conn, key: str | None, route: str, create) -> dict:
    """{"task": id} from create(), or the task an earlier request with the
    same key created. create() runs in the transaction and may refuse."""
    if key is not None and not (0 < len(key) <= 200):
        raise Refused("bad-idempotency-key", "an Idempotency-Key is 1-200 characters", 422)
    conn.execute("BEGIN IMMEDIATE")
    try:
        if key:
            row = conn.execute("SELECT route, task_id FROM idempotency WHERE key = ?", (key,)).fetchone()
            if row is not None:
                conn.execute("COMMIT")
                if row["route"] != route:
                    raise Refused("idempotency-key-reused", f"the key was sent with {row['route']}")
                return {"task": row["task_id"], "replayed": True}
        tid, who = create()
        if key:
            conn.execute("INSERT INTO idempotency (key, route, task_id, who, at) VALUES (?, ?, ?, ?, ?)",
                         (key, route, tid, who, db.now()))  # fmt: skip
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return {"task": tid}


def _since(since: str | None, id_col: str, ts_col: str) -> tuple[str, list]:
    if not since:
        return "", []
    if since.isdigit():
        return f" WHERE {id_col} > ?", [int(since)]
    return f" WHERE {ts_col} > ?", [since]


# --- the routes ---------------------------------------------------------------------------------------


class PickBody(BaseModel):
    """A release (kind + value), a link to parse, manual details (kind
    "manual", value: {artist, album, date?, tracks: [{title, seconds?}]}),
    or "none of these" (kind "skip")."""

    kind: str | None = None
    value: str | dict | list | None = None
    summary: str = ""
    link: str | None = None


class ImportBody(BaseModel):
    """These cards; or the picked cards of one artist folder; or, with
    neither, every picked card."""

    albums: list[str] | None = None
    artist: str | None = None


def register(app: FastAPI, settings, status, who) -> None:
    """The Review page and its API routes on the app."""

    @app.exception_handler(Refused)
    async def refused(request: Request, e: Refused):
        return JSONResponse({"detail": e.detail, "rule": e.rule, **e.extra}, status_code=e.status)

    def conn():
        return connect(settings.app_db)

    @app.get("/review", response_class=HTMLResponse, include_in_schema=False)
    def review_page(request: Request, artist: str | None = None, group: str | None = None, kind: str | None = None,
                    q: str | None = None, page: int = 1, finished: bool = False):  # fmt: skip
        group = group if group in GROUPS else None
        kind = kind if kind in VERDICTS else None
        c = conn()
        try:
            names = artist_names(c)
            runs = defaultdict(list)
            for f, a in names.items():
                runs[a].append(f)
            picked = Counter(names[r["artist_folder"]] for r in _picked(c, None))
            ctx = {"who": who(request), "s": status(), "artist": artist, "group": group, "kind": kind,
                   "q": q or "", "groups": list(GROUPS), "verdicts": VERDICTS,
                   "names": names, "runs": runs, "totals": counts(c, *where())}  # fmt: skip
            if artist is not None or (q and q.strip()):
                folders = folders_of(c, artist)
                w, p = where(group=group, folders=folders, q=q, kind=kind)
                ctx["units"], ctx["pages"] = page_of(c, w, p, page)
                ctx["page"] = min(max(page, 1), ctx["pages"])
                ctx["shown"] = counts(c, w, p)
                if artist is not None:
                    ctx["here"] = counts(c, *where(folders=folders))
                    ctx["imports"] = {artist: len(_picked(c, artist))}
                else:  # a search: each artist it found, with all of that artist's picked cards
                    found = c.execute(f"SELECT DISTINCT a.artist_folder{FROM}{w}", p).fetchall()
                    ctx["imports"] = {a: picked[a] for a in sorted({names[r[0]] for r in found}) if a}
            else:
                every = artists(c, group=group, kind=kind)
                # a status asked for shows every artist that has it
                left = [a for a in every if a["open"] or group]
                ctx["artists"] = every if finished else left
                ctx["over"], ctx["finished"], ctx["imports"] = len(every) - len(left), finished, picked
            return TEMPLATES.TemplateResponse(request, "review.html", ctx)
        finally:
            c.close()

    @app.get("/api/v1/albums")
    def api_albums(status: str | None = None, group: str | None = None, artist: str | None = None,
                   q: str | None = None, kind: str | None = None, limit: int = 100,
                   offset: int = 0) -> dict:  # fmt: skip
        """Cards, with counts by status for the same filter without the status."""
        c = conn()
        try:
            folders = folders_of(c, artist)
            w, p = where(status=status, group=group, folders=folders, q=q, kind=kind)
            limit = min(max(limit, 1), 1000)
            rows = c.execute(f"{CARD_SQL}{w} ORDER BY a.artist_folder, a.folder LIMIT ? OFFSET ?",
                             (*p, limit, max(offset, 0)))  # fmt: skip
            total = c.execute(f"SELECT COUNT(*){FROM}{w}", p).fetchone()[0]
            return {"total": total, "limit": limit, "offset": max(offset, 0),
                    "counts": counts(c, *where(folders=folders, q=q, kind=kind)),
                    "albums": [summary(r) for r in rows]}  # fmt: skip
        finally:
            c.close()

    @app.get("/api/v1/albums/{aid}")
    def api_album(aid: str):
        """One card: facts, verdict, candidates ranked with their evidence,
        pick, results, its disc set, scans, version (also the ETag)."""
        c = conn()
        try:
            d = card(c, read_card(c, aid))
        finally:
            c.close()
        return JSONResponse(d, headers={"ETag": f'"{d["version"]}"'})

    @app.get("/api/v1/albums/{aid}/scans/{path:path}")
    def api_scan(aid: str, path: str):
        """An image file under the card's folder; nothing outside it."""
        c = conn()
        try:
            r = read_card(c, aid)
        finally:
            c.close()
        try:
            root = os.path.realpath(r["folder"])
            target = os.path.realpath(os.path.join(root, path))
        except ValueError:
            raise Refused("outside-folder", "not a path in the card's folder", 400) from None
        if target == root or os.path.commonpath([root, target]) != root:
            raise Refused("outside-folder", "not a file in the card's folder", 403)
        if ext_of(target) not in IMAGE_TYPES:
            raise Refused("not-an-image", "only image files are served", 403)
        if not os.path.isfile(target):
            raise Refused("no-such-file", "no such file", 404)
        headers = {"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"}
        return FileResponse(target, media_type=IMAGE_TYPES[ext_of(target)], headers=headers)

    @app.get("/api/v1/review/artists")
    def api_review_artists(group: str | None = None, kind: str | None = None, q: str | None = None) -> list[dict]:
        """Artists with cards, their folders (one per run) and their counts by
        status and group; with a filter, only artists with a card in it."""
        c = conn()
        try:
            return artists(c, group=group, kind=kind, q=q)
        finally:
            c.close()

    @app.get("/api/v1/picks")
    def api_picks(artist: str | None = None, kind: str | None = None, auto: bool | None = None, limit: int = 500,
                  offset: int = 0) -> dict:  # fmt: skip
        c = conn()
        try:
            w, p = ["1 = 1"], []
            if artist is not None:
                p += folders_of(c, artist)
                w.append(f"a.artist_folder IN ({','.join('?' * len(p))})")
            if kind is not None:
                w.append("p.kind = ?")
                p.append(kind)
            if auto is not None:
                w.append("p.auto = ?")
                p.append(int(auto))
            sql = "FROM picks p JOIN albums a ON a.id = p.album_id WHERE " + " AND ".join(w)
            total = c.execute(f"SELECT COUNT(*) {sql}", p).fetchone()[0]
            rows = c.execute(
                f"SELECT p.*, a.folder, a.artist_folder, a.name, a.status {sql} ORDER BY p.at DESC LIMIT ? OFFSET ?",
                (*p, min(max(limit, 1), 5000), max(offset, 0)),
            )
            return {"total": total, "picks": [dict(r, auto=bool(r["auto"])) for r in rows]}
        finally:
            c.close()

    @app.get("/api/v1/results")
    def api_results(since: str | None = None, limit: int = 500) -> list[dict]:
        """Import results, oldest first; since: a result id or a UTC time."""
        c = conn()
        try:
            w, p = _since(since, "r.id", "r.at")
            rows = c.execute(
                f"SELECT r.*, a.folder, a.name, a.artist_folder FROM results r JOIN albums a ON a.id = r.album_id{w}"
                " ORDER BY r.id LIMIT ?",
                (*p, min(max(limit, 1), 5000)),
            )
            return [dict(r) for r in rows]
        finally:
            c.close()

    @app.get("/api/v1/events")
    def api_events(since: str | None = None, limit: int = 500) -> list[dict]:
        """The event log, oldest first; since: an event id or a UTC time."""
        c = conn()
        try:
            w, p = _since(since, "id", "ts")
            rows = c.execute(f"SELECT * FROM events{w} ORDER BY id LIMIT ?", (*p, min(max(limit, 1), 5000)))
            return [dict(r, detail=json.loads(r["detail"] or "{}")) for r in rows]
        finally:
            c.close()

    @app.put("/api/v1/albums/{aid}/pick")
    def api_pick(aid: str, body: PickBody, request: Request, dry_run: bool = False,
                 if_match_: str | None = Header(None, alias="If-Match")) -> dict:  # fmt: skip
        """Pick a release ({kind, value}), a link ({link}), manual details or
        "none of these" (kind skip). Needs If-Match: <version>."""
        version = if_match(if_match_)
        kind, value = review.pick_value(body.kind, body.value, body.link)
        summary_ = body.summary.strip()[:300]
        if not summary_ and kind == "manual":
            d = json.loads(value)
            summary_ = f"{d['artist']} – {d['album']}" + (f" ({d['date']})" if d.get("date") else "")
        elif not summary_ and body.link:
            summary_ = f"from a {kind} link"
        c = conn()
        try:
            if dry_run:
                row = read_card(c, aid)
                if row["version"] != version:
                    raise Refused("version-changed", f"the card changed: version {row['version']}, not {version}",
                                  version=row["version"])  # fmt: skip
                return {"dry_run": True, "album": aid, "pick": {"kind": kind, "value": value, "summary": summary_}}
            return review.set_pick(c, aid, version, kind, value, summary_, who(request))
        finally:
            c.close()

    @app.delete("/api/v1/albums/{aid}/pick")
    def api_clear_pick(aid: str, request: Request, dry_run: bool = False,
                       if_match_: str | None = Header(None, alias="If-Match")) -> dict:  # fmt: skip
        """Clear the card's pick (the pick only; no files change). Needs
        If-Match, and Content-Type: application/json like every write that
        does not come from the page."""
        version = if_match(if_match_)
        c = conn()
        try:
            if dry_run:
                row = read_card(c, aid)
                if not row["p_kind"]:
                    raise Refused("not-picked", "the card has no pick")
                return {"dry_run": True, "album": aid, "clears": pick_of(row)}
            return review.clear_pick(c, aid, version, who(request))
        finally:
            c.close()

    @app.post("/api/v1/albums/{aid}/identify")
    def api_identify(aid: str, request: Request, dry_run: bool = False,
                     idempotency_key: str | None = Header(None)) -> dict:  # fmt: skip
        """An identify task for the card (and its disc set)."""
        c = conn()
        try:
            read_card(c, aid)
            args = {"albums": [aid]}
            if dry_run:
                return {"dry_run": True, "kind": "identify", "albums": [r["id"] for r in identify_task.select(c, args)]}
            return idempotent(c, idempotency_key, f"POST /albums/{aid}/identify",
                              lambda: (tasks.enqueue(c, "identify", args, who=who(request)), who(request)))  # fmt: skip
        finally:
            c.close()

    @app.post("/api/v1/cards")
    def api_cards(request: Request, dry_run: bool = False, idempotency_key: str | None = Header(None)) -> dict:
        """A cards task: a card for every parked album without one, and their
        identification after it. dry_run: the folders it would add."""
        c = conn()
        try:
            if dry_run:
                return {"dry_run": True, "folders": [p["folder"] for p in parked_cards.missing(c, settings)]}

            def create():
                kind = parked_cards.KIND
                t = c.execute("SELECT id FROM tasks WHERE kind = ? AND state = 'queued'", (kind,)).fetchone()
                return (t["id"] if t else tasks.enqueue(c, kind, who=who(request))), who(request)

            return idempotent(c, idempotency_key, "POST /cards", create)
        finally:
            c.close()

    @app.post("/api/v1/picks/import")
    def api_import(request: Request, body: ImportBody | None = None, dry_run: bool = False,
                   idempotency_key: str | None = Header(None)) -> dict:  # fmt: skip
        """An import-picks task: these cards, an artist's picked cards, or
        every picked card. It moves files on the share. dry_run: the cards it
        would import, and why the others would not be."""
        body = body or ImportBody()
        c = conn()
        try:

            def plan() -> tuple[list, dict]:
                if body.albums:
                    cards, skipped = picks.select(c, body.albums)
                else:
                    cards, skipped = _picked(c, body.artist), {}
                return cards, skipped

            if dry_run:
                cards, skipped = plan()
                return {"dry_run": True, "groups": len(picks.groups_of(cards)), "skipped": skipped,
                        "albums": [{"id": r["id"], "folder": r["folder"], "kind": r["kind"], "value": r["value"]}
                                   for r in cards]}  # fmt: skip

            def create():
                cards, skipped = plan()
                if not cards:
                    raise Refused("nothing-picked", "no card to import" + (f": {skipped}" if skipped else ""))
                ids = [r["id"] for r in cards] if (body.albums or body.artist is not None) else None
                return picks.queue(c, ids, who=who(request)), who(request)

            what = ",".join(sorted(body.albums)) if body.albums else (body.artist or "*")
            return idempotent(c, idempotency_key, f"POST /picks/import {what}", create)
        finally:
            c.close()

    @app.get("/api/v1/albums/{aid}/spectrum/{n}")
    def api_spectrum(aid: str, n: int) -> FileResponse:
        """The spectrogram of the n-th file that made the import leave the
        folder to a person."""
        c = conn()
        try:
            held = json.loads(read_card(c, aid)["facts"] or "{}").get("held") or {}
        finally:
            c.close()
        pics = [f.get("picture") or "" for f in held.get("files") or []]
        if not 0 <= n < len(pics) or not os.path.isfile(pics[n]):
            return JSONResponse({"detail": "no such spectrogram"}, status_code=404)
        return FileResponse(pics[n], media_type="image/png")

    @app.post("/api/v1/albums/{aid}/cut")
    def api_cut(aid: str, request: Request, dry_run: bool = False,
                idempotency_key: str | None = Header(None)) -> dict:  # fmt: skip
        """A cut task: the card's discs in one file each become a file per
        track, the originals set aside. Only for a card that waits."""
        c = conn()
        try:
            r = read_card(c, aid)
            facts = json.loads(r["facts"] or "{}")
            if r["status"] in picks.DONE or not facts.get("discs"):
                raise Refused("nothing-to-cut", "the card has no disc in one file that waits")
            if open_tasks(c).get(aid):
                raise Refused("task-open", "the card has a task open")
            if dry_run:
                return {"dry_run": True, "kind": wholes.CUT, "album": aid, "discs": facts["discs"]}
            return idempotent(c, idempotency_key, f"POST /albums/{aid}/cut",
                              lambda: (wholes.queue_cut(c, aid, who(request)), who(request)))  # fmt: skip
        finally:
            c.close()

    def card_task(kind_name: str, aid: str, request: Request, dry_run: bool, key: str | None) -> dict:
        c = conn()
        try:

            def check():
                r = read_card(c, aid)
                if kind_name == "undo" and r["status"] not in picks.IMPORTED:
                    raise Refused("not-imported", f"the card is {r['status']}: only an imported card is undone")
                if kind_name == "reimport" and (not r["p_kind"] or r["p_kind"] == "skip"):
                    raise Refused("not-picked", "the card has no release picked")
                if kind_name == "reimport" and r["status"] == "double":
                    raise Refused("double", "the pick was refused as a double: pick another release first")
                busy = [t for t in open_tasks(c).get(aid, []) if t["kind"] in picks.CARD_KINDS]
                if busy:
                    raise Refused("task-open", f"task {busy[0]['id']} ({busy[0]['kind']}) is {busy[0]['state']}")
                return r

            if dry_run:
                r = check()
                moves = kind_name == "undo" or r["status"] in picks.IMPORTED
                return {"dry_run": True, "kind": kind_name, "album": aid, "status": r["status"], "pick": pick_of(r),
                        "moves_files": moves}  # fmt: skip

            def create():
                check()
                return picks.queue_card(c, kind_name, aid, who=who(request)), who(request)

            return idempotent(c, key, f"POST /albums/{aid}/{kind_name}", create)
        finally:
            c.close()

    @app.post("/api/v1/albums/{aid}/undo")
    def api_undo(aid: str, request: Request, dry_run: bool = False,
                 idempotency_key: str | None = Header(None)) -> dict:  # fmt: skip
        """An undo task: the imported files back into the card's folder (it
        moves files on the share). The task's result names the `beet remove`
        a person runs."""
        return card_task("undo", aid, request, dry_run, idempotency_key)

    @app.post("/api/v1/albums/{aid}/reimport")
    def api_reimport(aid: str, request: Request, dry_run: bool = False,
                     idempotency_key: str | None = Header(None)) -> dict:  # fmt: skip
        """A reimport task: undo when imported, then the import again once
        beets no longer lists the album taken back."""
        return card_task("reimport", aid, request, dry_run, idempotency_key)


def _picked(conn, artist: str | None) -> list:
    """The cards an import of every picked card takes (of one artist)."""
    cards, _ = picks.select(conn, None)
    folders = folders_of(conn, artist)
    return [r for r in cards if folders is None or r["artist_folder"] in folders]
