"""The folders of the downloads, artist by artist, and what a comparison
covered of them.

An artist's folders are those the last comparison took in, those added by
hand, and those whose name holds the artist's. Each is one of:

  not compared   no comparison of this artist took it in
  changed        files came or went in it after the comparison
  compared       as the comparison saw it
  unchecked      compared, but the disk did not answer in time to say more

A comparison keeps a stamp of each folder (bring.stamp), and the page takes
the stamps again: directories only, a few seconds at most, kept for a minute.
What is not ready by then is walked to the end behind the page, for the next
load. A comparison from before there were stamps goes by its time: a
directory changed after it."""

import json
import os
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime

from . import bring

KEEP = 60.0  # seconds a stamp counts as fresh
BUDGET = 2.0  # seconds a page waits for stamps
ORDER = {"not compared": 0, "changed": 1, "compared": 2, "unchecked": 2}


class Stamps:
    def __init__(self):
        self.lock, self.pool = threading.Lock(), ThreadPoolExecutor(bring.READERS)
        self.known, self.walking = {}, {}  # path: (when it was taken, the stamp); path: its future

    def _walk(self, path: str) -> tuple[float, dict | None]:
        got = time.time(), bring.stamp(path)
        with self.lock:
            self.known[path] = got
            self.walking.pop(path, None)
        return got

    def get(self, want: dict[str, float]) -> dict[str, dict | None]:
        """The stamp of each path, taken after the time given with it; None
        for one that is not ready in time or cannot be read."""
        now, out, jobs = time.time(), {}, {}
        with self.lock:
            for path, after in want.items():
                taken, stamp = self.known.get(path, (0.0, None))
                # `after` is in whole seconds
                if now - taken < KEEP and taken > after + 1:
                    out[path] = stamp
                    continue
                if path not in self.walking:
                    self.walking[path] = self.pool.submit(self._walk, path)
                jobs[path] = self.walking[path]
        wait(jobs.values(), timeout=BUDGET)
        for path, job in jobs.items():
            taken, stamp = job.result() if job.done() else (0.0, None)
            out[path] = stamp if taken >= want[path] else None
        return out


def names(conn, settings) -> list[str]:
    """The artists there are: in the queue, or compared by hand."""
    rows = conn.execute("SELECT name FROM artists UNION SELECT artist FROM brings ORDER BY 1")
    return [r[0] for r in rows if bring.good_name(settings, r[0])]


def by_name(artists: list[str], folders: list[str]) -> dict[str, str]:
    """The artist each folder's name holds, the longest one; '' for none."""
    keys = sorted(((bring.norm(n), n) for n in artists if len(bring.norm(n)) > 2), key=lambda k: -len(k[0]))
    return {f: next((n for k, n in keys if k in bring.norm(f)), "") for f in folders}


def _stored(conn) -> dict[str, dict]:
    """What the page needs of each comparison: the results themselves are big."""
    rows = conn.execute(
        """SELECT artist, also, summary, updated, result <> '' AS compared,
                  json_extract(NULLIF(result, ''), '$.tops') AS tops,
                  json_extract(NULLIF(result, ''), '$.stamps') AS stamps,
                  (SELECT json_group_array(json_extract(value, '$.folder'))
                   FROM json_each(NULLIF(result, ''), '$.new')) AS releases
           FROM brings""")  # fmt: skip
    return {r["artist"]: {
        "also": json.loads(r["also"]), "tops": json.loads(r["tops"] or "[]"), "stamps": json.loads(r["stamps"] or "{}"),
        "releases": Counter(f.split(os.sep)[0] for f in json.loads(r["releases"])),
        "updated": r["updated"] if r["compared"] else "",
        "summary": json.loads(r["summary"]) if r["compared"] else None,
    } for r in rows}  # fmt: skip


NONE = {"also": [], "tops": [], "stamps": {}, "releases": {}, "updated": "", "summary": None}


def _state(row: dict, folder: str, now: dict | None) -> str:
    if folder not in row["tops"]:
        return "not compared"
    if now is None:
        return "unchecked"
    then = row["stamps"].get(folder)
    changed = now != then if then else now["mtime"] // 10**9 > _seconds(row["updated"])
    return "changed" if changed else "compared"


def _seconds(updated: str) -> float:
    return datetime.fromisoformat(updated).timestamp()


def listing(conn, settings, stamps: Stamps, comparing: set[str] = frozenset(), only: str | None = None) -> dict:
    """`by_artist`: a block per artist with its folders, those to compare
    first; `folders`: every folder with the artist its name holds; `no_artist`:
    the folders in no block. With `only`, that artist's block alone."""
    folders, artists, rows = bring.top_folders(settings), names(conn, settings), _stored(conn)
    named = by_name(artists, folders)
    theirs = {a: {*r["tops"], *r["also"]} for a, r in rows.items()}
    for f, a in named.items():
        if a:
            theirs.setdefault(a, set()).add(f)
    if only is not None:
        theirs = {only: theirs.get(only, set())}
    theirs = {a: [f for f in folders if f in fs] for a, fs in theirs.items()}
    down, want = bring.downloads(settings), {}
    for a, fs in theirs.items():
        for f in set(fs) & set(rows.get(a, NONE)["tops"]):
            path = os.path.join(down, f)
            want[path] = max(want.get(path, 0.0), _seconds(rows[a]["updated"]))
    got = stamps.get(want)
    blocks = []
    for a, fs in theirs.items():
        row, key = rows.get(a, NONE), bring.norm(a)
        if not fs and not row["updated"] and only is None:
            continue
        lines = [{"folder": f, "state": _state(row, f, got.get(os.path.join(down, f))),
                  "releases": row["releases"].get(f, 0)} for f in fs]  # fmt: skip
        lines.sort(key=lambda x: (ORDER[x["state"]], x["folder"].casefold()))
        states = Counter(x["state"] for x in lines)
        blocks.append({
            "artist": a, "updated": row["updated"], "summary": row["summary"], "folders": lines,
            "new": states["not compared"], "changed": states["changed"],
            # what a comparison would not find by the artist's name
            "also": [f for f in fs if not key or key not in bring.norm(f)], "comparing": a in comparing,
        })  # fmt: skip
    blocks.sort(key=lambda b: (not (b["new"] or b["changed"]), b["artist"].casefold(), b["artist"]))
    held = {f for fs in theirs.values() for f in fs}
    return {"by_artist": blocks, "artists": artists, "no_artist": [f for f in folders if f not in held],
            "folders": [{"folder": f, "artist": a} for f, a in named.items()]}  # fmt: skip
