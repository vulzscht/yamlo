"""The folders of the downloads, artist by artist, and what a comparison
covered of them.

The artists are the known ones: a list the operator gives (`yamlo
known-artists`), since the queue also holds folders that are a genre or a pile
to sort, and whoever was compared by hand. Without a list, all of the queue.

An artist's folders are those the last comparison took in, those added by
hand, and those whose name holds the artist's, unless a person gave the folder
to another. Collections (various.py) stand in a section of their own, and with
them the folders no artist has. Each folder is one of:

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
import re
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime

from . import bring, tasks, various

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


KNOWN = "known_artists"  # the setting


def known(conn) -> list[str]:
    return json.loads(tasks.setting(conn, KNOWN, "[]"))


def names(conn, settings) -> list[str]:
    """The artists there are: the known ones, each by the name of its folder
    when it has one, and those compared by hand. No list: all of the queue."""
    queue = [r[0] for r in conn.execute("SELECT name FROM artists ORDER BY name")]
    by_hand = [r[0] for r in conn.execute("SELECT artist FROM brings")]
    listed = {bring.norm(n): n for n in reversed(known(conn))}
    if listed:
        queue = [n for n in queue if not re.search(r" \(\d+\)$", n)]  # a second folder of an artist
        have = {bring.norm(n) for n in queue}
        queue = [n for n in queue if bring.norm(n) in listed] + [n for k, n in listed.items() if k not in have]
    return sorted(n for n in {*queue, *by_hand} if bring.good_name(settings, n))


def by_name(artists: list[str], folders: list[str]) -> dict[str, str]:
    """The artist each folder's name holds: one at its start before one
    further on, then the longest; '' for none."""
    keys = [(len(bring.norm(n)), n) for n in artists if len(bring.norm(n)) > 2]
    keys.sort(key=lambda k: -k[0])  # stable: of two names alike the first
    out = {}
    for f in folders:
        text = bring.norm(f)
        found = [(bring.holds(f, n), size, n) for size, n in keys if bring.norm(n) in text]
        best = max(found, key=lambda x: x[:2], default=(0, 0, ""))
        out[f] = best[2] if best[0] else ""
    return out


def collection_name(settings, folder: str, artists: list[str], collections: set[str]) -> str:
    """What a folder without an artist is compared as: its name without the
    trimmings, or as it is when an artist is called that."""
    name = various.name_of(folder)
    taken = {bring.norm(a) for a in artists if a not in collections}
    return name if bring.norm(name) not in taken | {""} and bring.good_name(settings, name) else folder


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
    first, `various` for a collection; `folders`: every folder with the artist
    its name holds; `no_artist`: the folders in no block, and in `names` what
    each would be called as a collection. With `only`, that artist's block
    alone."""
    folders, artists, rows = bring.top_folders(settings), names(conn, settings), _stored(conn)
    named = by_name(artists, folders)
    theirs = {a: {*r["tops"], *r["also"]} for a, r in rows.items()}
    given = {f for r in rows.values() for f in r["also"]}
    for f, a in named.items():
        if a and (f not in given or f in theirs.get(a, ())):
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
    blocks, collections = [], set(various.groups(conn))
    for a, fs in theirs.items():
        row = rows.get(a, NONE)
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
            "also": [f for f in fs if not bring.holds(f, a)], "comparing": a in comparing,
            "various": a in collections,
        })  # fmt: skip
    blocks.sort(key=lambda b: (not (b["new"] or b["changed"]), b["artist"].casefold(), b["artist"]))
    held = {f for fs in theirs.values() for f in fs}
    loose = [f for f in folders if f not in held]
    return {"by_artist": blocks, "artists": artists, "no_artist": loose,
            "names": {f: collection_name(settings, f, artists, collections) for f in loose},
            "folders": [{"folder": f, "artist": a} for f, a in named.items()]}  # fmt: skip
