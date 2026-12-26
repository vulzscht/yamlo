"""The Queue page's data: the artists by status, what runs now and its log,
what stopped and why, the free space above the floor, and the loop switch.
The page and `/api/v1/queue` show the same dict."""

import contextlib
import csv
import glob
import json
import os
import re
import sqlite3
from collections import Counter

from . import library, tasks
from .wholes import store as wholes

LOG_TAIL_BYTES = 6000
# the tagger colours its output; the page shows plain text
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
SHOW = 30


def _rel(path: str, root: str) -> str:
    return os.path.relpath(path, root) if root and path.startswith(root.rstrip("/") + "/") else path


def decode_stops(settings, artist: str, limit: int = 15) -> list[dict]:
    """The files that stopped the artist's decode (decode.tsv), as the page
    lists them under a stopped artist."""
    if not settings.work_dir:
        return []
    path = os.path.join(str(settings.work_dir), artist, "decode.tsv")
    if not os.path.exists(path):
        return []
    root = str(settings.music_root or "")
    out = []
    with open(path, encoding="utf-8") as fh:
        for r in csv.reader(fh, delimiter="\t"):
            if len(r) > 3 and r[3] == "stop":
                err = (r[4] if len(r) > 4 else "")[:300]
                out.append({"path": _rel(r[0], root), "size": r[1], "codec": r[2], "error": err})
                if len(out) >= limit:
                    break
    return out


def log_tail(settings, artist: str, plan: bool = False) -> str:
    base = os.path.join(str(settings.data_dir), "plans") if plan else str(settings.work_dir or "")
    logs = sorted(glob.glob(os.path.join(glob.escape(base), glob.escape(artist), "run-*.log")))
    if not logs:
        return ""
    with open(logs[-1], "rb") as fh:
        fh.seek(0, os.SEEK_END)
        fh.seek(max(0, fh.tell() - LOG_TAIL_BYTES))
        text = fh.read().decode("utf-8", "replace")
    text = text.split("\n", 1)[-1] if len(text) >= LOG_TAIL_BYTES else text
    return ANSI.sub("", text)


def space(settings) -> dict:
    root = str(settings.music_root or "")
    if not root or not os.path.isdir(root):
        return {"ok": False}
    st = os.statvfs(root)
    free = st.f_bavail * st.f_frsize
    return {"ok": True, "free": free, "floor": settings.min_free_bytes, "above_floor": free - settings.min_free_bytes}


def _artist(r) -> dict:
    return {k: r[k] for k in ("name", "status", "audio_files", "size_bytes", "note", "source", "task_id", "updated")}


def _task(r) -> dict:
    d = {k: r[k] for k in ("id", "kind", "state", "step", "note", "error", "who", "created", "updated")}
    d["args"] = json.loads(r["args"] or "{}")
    d["stop_requested"] = bool(r["stop_requested"])
    return d


def name_targets(open_tasks: list[dict], settings, conn=None) -> None:
    """`about` on each task: what it works on, in words. The artist, the
    album's name from beets, or the last part of a folder; "" for a task
    about the whole library."""
    path = library.db_path(settings)
    beets = library.connect_ro(path) if path is not None and path.is_file() else None
    try:
        for t in open_tasks:
            a = t["args"]
            album = a.get("album_id") or a.get("album")
            t["about"] = str(a.get("artist") or "")
            if isinstance(album, int):
                row = None
                if album < 0 and conn is not None:
                    whole = wholes.get(conn, album)
                    row = (whole["albumartist"], whole["album"]) if whole else None
                elif beets is not None:
                    with contextlib.suppress(sqlite3.Error):  # beets is writing: the number does
                        row = beets.execute("SELECT albumartist, album FROM albums WHERE id = ?", (album,)).fetchone()
                t["about"] = f"{row[0]} – {row[1]}" if row else f"album {album}"
            elif not t["about"]:
                folder = a.get("folder") or a.get("source") or a.get("target")
                t["about"] = os.path.basename(folder.rstrip("/")) if isinstance(folder, str) else ""
    finally:
        if beets is not None:
            beets.close()


def data(conn, settings) -> dict:
    rows = list(conn.execute("SELECT * FROM artists"))
    counts = Counter(r["status"].split(":")[0] for r in rows)
    by = {}
    for r in rows:
        by.setdefault(r["status"].split(":")[0], []).append(r)
    stopped = sorted(by.get("stopped", []) + by.get("failed", []), key=lambda r: r["updated"], reverse=True)
    queued = sorted(by.get("queued", []), key=lambda r: (r["size_bytes"] is None, r["size_bytes"] or 0, r["name"]))
    done = sorted(by.get("imported", []) + by.get("parked", []) + by.get("freed", []),
                  key=lambda r: r["updated"], reverse=True)  # fmt: skip
    open_sql = "SELECT * FROM tasks WHERE state IN ('queued', 'running') ORDER BY id"
    open_tasks = [_task(t) for t in conn.execute(open_sql)]
    name_targets(open_tasks, settings, conn)
    running = [t for t in open_tasks if t["state"] == "running"]
    for t in running:  # only an artist's run keeps a log of its own
        artist = t["args"].get("artist", "") if t["kind"] == "artist" else ""
        t["log"] = log_tail(settings, artist, bool(t["args"].get("plan"))) if artist else ""
    stopped_out = []
    for r in stopped:
        a = _artist(r)
        t = tasks.get(conn, r["task_id"]) if r["task_id"] else None
        a["task"] = _task(t) if t else None
        if r["status"] == "stopped:decode":
            a["decode_stops"] = decode_stops(settings, r["name"])
        stopped_out.append(a)
    plan_sql = (
        "SELECT * FROM tasks WHERE kind = 'artist' AND json_extract(args, '$.plan') = 1 ORDER BY id DESC LIMIT 10"
    )
    plans = [_task(t) for t in conn.execute(plan_sql)]
    for p in plans:
        res = conn.execute("SELECT result FROM task_steps WHERE task_id = ? AND step = 'finish'", (p["id"],)).fetchone()
        p["result"] = json.loads(res["result"]) if res else None
    return {
        "counts": dict(sorted(counts.items())),
        "total": len(rows),
        "loop": tasks.setting(conn, "loop", "off"),
        "space": space(settings),
        "running": running,
        "open_tasks": open_tasks,
        "waiting": [t for t in open_tasks if t["state"] == "queued"],
        "stopped": stopped_out,
        "queued": [_artist(r) for r in queued[:SHOW]],
        "queued_more": max(0, len(queued) - SHOW),
        "recent": [_artist(r) for r in done[:SHOW]],
        "plans": plans,
    }
