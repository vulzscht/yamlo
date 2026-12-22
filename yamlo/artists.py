"""The artist queue: one row per artist folder at the collection's root.

- `import_tracker` takes the queue an earlier tool kept: a `tracker.tsv` in
  the work dir (artist, status, audio_files, size_gb, images, ..., note),
  with each artist's state folder beside it (`decode.tsv`, `parked.tsv`,
  `status.json`). Its statuses map onto yamlo's; the row is kept as it was.
  A row yamlo has run since is left alone, so the import can run again.
- `scan` adds every folder at the root not yet in the queue, `queued`, with
  its audio count and size.

Statuses: queued, running:<step>, stopped:<step>, failed:<step>, imported
(every album in the library), parked (some wait in the inbox for a person),
freed (the originals were deleted after the check), empty (a folder with no
audio in it: recorded, never run).
"""

import csv
import fnmatch
import json
import os
from collections import Counter

from . import db, tasks
from .text import AUDIO_EXTS, ext_of, junk_name

# an earlier tool's status -> yamlo's
STATUS = {"originals-freed": "freed", "waiting-in-beets-flask": "parked", "imported": "imported", "queued": "queued"}


def map_status(old: str) -> str:
    if old in STATUS:
        return STATUS[old]
    head, _, step = old.partition(":")
    if head in ("stopped", "failed") and step:
        return f"{head}:{step}"
    if head == "running" and step:
        return f"stopped:{step}"  # the run ended without saying how
    return "queued" if not old else f"stopped:{old}"


def _count_rows(path: str, pred) -> int:
    if not os.path.exists(path):
        return 0
    with open(path, encoding="utf-8") as fh:
        return sum(1 for r in csv.reader(fh, delimiter="\t") if r and pred(r))


def _num(v: str, scale: float = 1) -> int | None:
    try:
        return int(float(v) * scale)
    except (TypeError, ValueError):
        return None


def read_tracker(work_dir: str) -> list[dict]:
    path = os.path.join(work_dir, "tracker.tsv")
    with open(path, encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh, delimiter="\t"))
    out = []
    for r in rows:
        name = r.get("artist", "")
        if not name:
            continue
        state = os.path.join(work_dir, name)
        extra = {
            "decode_stops": _count_rows(os.path.join(state, "decode.tsv"), lambda x: len(x) > 3 and x[3] == "stop"),
            "parked_albums": _count_rows(os.path.join(state, "parked.tsv"), lambda x: len(x) > 1 and x[1] == "album"),
        }
        out.append(
            {
                "name": name,
                "status": map_status(r.get("status", "")),
                "audio_files": _num(r.get("audio_files")),
                "size_bytes": _num(r.get("size_gb"), 1e9),
                "images": _num(r.get("images")),
                "note": r.get("note", ""),
                "source_row": {**r, **extra},
            }
        )
    return out


def import_tracker(conn, work_dir: str, apply: bool = False, who: str = "") -> dict:
    """Counts: by status, and how many rows were new, refreshed, or left
    alone because yamlo has run that artist since."""
    rows = read_tracker(work_dir)
    have = {r["name"]: r for r in conn.execute("SELECT name, source, task_id FROM artists")}
    c: Counter = Counter()
    for r in rows:
        c[f"status {r['status']}"] += 1
        old = have.get(r["name"])
        if old is not None and (old["source"] != "tracker" or old["task_id"] is not None):
            c["left alone (yamlo's own)"] += 1
            continue
        c["refreshed" if old else "new"] += 1
        if not apply:
            continue
        conn.execute(
            """INSERT INTO artists (name, status, audio_files, size_bytes, images, note, source, source_row, updated)
               VALUES (?, ?, ?, ?, ?, ?, 'tracker', ?, ?)
               ON CONFLICT (name) DO UPDATE SET status = excluded.status, audio_files = excluded.audio_files,
                   size_bytes = excluded.size_bytes, images = excluded.images, note = excluded.note,
                   source = 'tracker', source_row = excluded.source_row, updated = excluded.updated""",
            (r["name"], r["status"], r["audio_files"], r["size_bytes"], r["images"], r["note"],
             json.dumps(r["source_row"], ensure_ascii=False), db.now()),
        )  # fmt: skip
    c["rows"] = len(rows)
    if apply:
        tasks.event(conn, "tracker imported", who, counts=dict(c))
    return dict(sorted(c.items()))


def skipped(name: str, settings) -> bool:
    if name.startswith((".", "@")):
        return True
    own = {os.path.basename(str(p)) for p in (settings.work_dir, settings.inbox_dir, settings.library_dir,
                                              settings.torrents_dir, settings.play_dir) if p}  # fmt: skip
    return name in own or any(fnmatch.fnmatchcase(name, pat) for pat in settings.root_skip)


def measure(folder: str) -> tuple[int, int]:
    """(audio files, bytes of every file) under the folder."""
    n = size = 0
    for dp, dns, fns in os.walk(folder):
        dns[:] = [d for d in dns if not d.startswith((".", "@"))]
        for f in fns:
            try:
                size += os.lstat(os.path.join(dp, f)).st_size
            except OSError:
                continue
            n += ext_of(f) in AUDIO_EXTS and not junk_name(f)
    return n, size


def scan(conn, settings, who: str = "") -> dict[str, list[str]]:
    """New folders at the root into the queue: `queued` when they hold
    audio, `empty` when not. A queued folder from an earlier scan that has
    no audio any more becomes `empty` too, so the loop never runs it."""
    root = str(settings.music_root)
    have = {r["name"] for r in conn.execute("SELECT name FROM artists")}
    out: dict[str, list[str]] = {"new": [], "empty": []}
    for name in sorted(os.listdir(root)):
        path = os.path.join(root, name)
        if name in have or skipped(name, settings) or not os.path.isdir(path) or os.path.islink(path):
            continue
        n, size = measure(path)
        status = "queued" if n else "empty"
        conn.execute(
            "INSERT INTO artists (name, status, audio_files, size_bytes, source, updated) VALUES (?, ?, ?, ?,"
            " 'scan', ?)",
            (name, status, n, size, db.now()),
        )
        out["new" if n else "empty"].append(name)
    queued = [r["name"] for r in conn.execute(
        "SELECT name FROM artists WHERE status = 'queued' AND source = 'scan' AND task_id IS NULL")]  # fmt: skip
    for name in queued:
        path = os.path.join(root, name)
        n, size = measure(path) if os.path.isdir(path) else (0, 0)
        if not n:
            conn.execute(
                "UPDATE artists SET status = 'empty', audio_files = 0, size_bytes = ?, updated = ? WHERE name = ?",
                (size, db.now(), name),
            )
            out["empty"].append(name)
    tasks.event(conn, "root scanned", who, **out)
    return out


tasks.kind("scan", [("scan", lambda run: scan(run.conn, run.settings, run.task["who"]))])
