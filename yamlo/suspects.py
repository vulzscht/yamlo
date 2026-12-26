"""Suspect matches: albums of the library that may be on the wrong release,
the candidates for a re-match.

  as-is     albums without a MusicBrainz release (imported as they were)
  checked   task kind `library-check`: each matched album's items beside its
            release, as the re-match's dry run shows them (`rematch.diff`,
            MusicBrainz through the shared cache). A suspect: a track count,
            a disc count, a title or a length (over rematch.TOLERANCE
            seconds) that differs. Not one: an album that is a part of its
            release (every track here on it, as it is, the release has
            more: a box's one disc, a deluxe edition's bonus tracks); those
            are listed apart.

The check keeps its state in <work dir>/library-check/state.json, {album id:
{mbid, counts}}, written every SAVE_EVERY albums and when the worker stops,
so a check a restart interrupted goes on where it was. An album is checked
again when its release changed, its last check failed (MusicBrainz not
answering) or it was judged by older rules (RULES); `again=true` checks
every album not checked since the task was made. It reads beets' database only and changes nothing.
"""

import json
import os

from . import db, library, rematch, tasks
from .net import NetError
from .pipeline import work_dir
from .wholes import store as wholes

KIND = "library-check"
SAVE_EVERY = 25
RULES = 3  # bumped when what counts as a difference changes: every album is checked again


def state_path(settings) -> str:
    return os.path.join(work_dir(settings), "library-check", "state.json")


def load(settings) -> dict:
    try:
        with open(state_path(settings), encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return {}


def save(settings, state: dict) -> None:
    p = state_path(settings)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p + ".new", "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False)
    os.replace(p + ".new", p)


def matched(conn) -> list[tuple[int, str]]:
    return [(r["id"], library.text(r["mb_albumid"])) for r in conn.execute(
        "SELECT id, mb_albumid FROM albums WHERE coalesce(mb_albumid, '') != '' ORDER BY id")]  # fmt: skip


def summary(d: dict) -> dict:
    return {"mbid": d["release"]["id"], "release": f"{d['release']['artist']} - {d['release']['title']}",
            "date": d["release"].get("date"), "country": d["release"].get("country"),
            "count": d["count"], "discs": d["discs"], "titles_differ": d["titles_differ"],
            "lengths_differ": d["lengths_differ"], "extra": d["extra"], "missing": d["missing"],
            "checked": db.now(), "rules": RULES}  # fmt: skip


def part(s: dict) -> bool:
    """Every track here is on the release, as it is, and the release has more:
    a box's one disc, a deluxe edition's bonus tracks. Not a wrong match."""
    return (not s.get("error") and s.get("missing", 0) > 0 and not s.get("extra") and s["titles_differ"] == 0
            and s["lengths_differ"] == 0)  # fmt: skip


def suspect(s: dict) -> bool:
    if s.get("error") or part(s):
        return False
    return (s["count"]["album"] != s["count"]["release"] or s["discs"]["album"] != s["discs"]["release"]
            or s["titles_differ"] > 0 or s["lengths_differ"] > 0)  # fmt: skip


def due(s: dict | None, mbid: str, since: str | None) -> bool:
    """Check this album (again)?"""
    if not s or s.get("mbid") != mbid or s.get("error") or s.get("rules") != RULES:
        return True
    return since is not None and (s.get("checked") or "") <= since  # db.now() is to the second


def step_check(run: tasks.Run) -> dict:
    path = library.db_path(run.settings)
    if path is None or not path.is_file():
        raise tasks.Stopped("no beets library")
    base = str(run.settings.library_dir or "")
    state = load(run.settings)
    since = run.task["created"] if run.args.get("again") else None
    conn = library.connect_ro(path)
    try:
        whole = {a["id"]: a for a in map(wholes.view, wholes.all_there(run.conn)) if a["mb_albumid"]}
        both = matched(conn) + [(aid, a["mb_albumid"]) for aid, a in whole.items()]
        todo = [(aid, mbid) for aid, mbid in both if due(state.get(str(aid)), mbid, since)]
        n = 0
        for aid, mbid in todo:
            if run.stopping():
                save(run.settings, state)
                raise tasks.Interrupted()
            a = whole.get(aid) or library.album(conn, aid, base)
            if a is None:
                continue
            try:
                state[str(aid)] = summary(rematch.diff(a, rematch.fetch_release(run.settings, mbid)))
            except NetError as e:
                state[str(aid)] = {"mbid": mbid, "error": str(e)[:200], "checked": db.now()}
            n += 1
            if n % SAVE_EVERY == 0:
                save(run.settings, state)
    finally:
        conn.close()
    save(run.settings, state)
    out = {"checked": n, "albums": len(state), "suspects": sum(suspect(s) for s in state.values()),
           "errors": sum(bool(s.get("error")) for s in state.values())}  # fmt: skip
    tasks.event(run.conn, "library checked", run.task["who"], run.id, **out)
    return out


tasks.kind(KIND, [("check", step_check)])


def open_task(conn) -> dict | None:
    r = conn.execute("SELECT id, state FROM tasks WHERE kind = ? AND state IN ('queued', 'running') ORDER BY id"
                     " LIMIT 1", (KIND,)).fetchone()  # fmt: skip
    return dict(r) if r else None


def report(settings, lib_path, conn=None) -> dict:
    """The as-is albums, the suspects (most off first), the albums that are a
    part of their release, and the check's progress."""
    base = str(settings.library_dir or "")
    state = load(settings)
    lc = library.connect_ro(lib_path)
    try:
        rows = {r["id"]: r for r in library.search(lc, "", 100_000, base)}
        total = len(matched(lc))
        for a in map(wholes.summary, wholes.all_there(conn)) if conn is not None else ():
            rows[a["id"]] = a
            total += bool(a["mb_albumid"])
    finally:
        lc.close()
    as_is = [r for r in rows.values() if not r.get("mb_albumid")]
    sus, parts = [], []
    for aid, s in state.items():
        r = rows.get(int(aid))
        if r is None or r.get("mb_albumid") != s.get("mbid"):
            continue
        if part(s):
            parts.append({**{k: r.get(k) for k in ("id", "albumartist", "album", "year", "tracks", "folder")}, **s})
            continue
        if not suspect(s):
            continue
        off = abs(s["count"]["album"] - s["count"]["release"])
        sus.append({**{k: r.get(k) for k in ("id", "albumartist", "album", "year", "tracks", "folder")}, **s,
                    "off": off})  # fmt: skip
    sus.sort(key=lambda s: (-s["off"], -s["titles_differ"], -s["lengths_differ"], s["id"]))
    current = sum(1 for aid, s in state.items()
                  if int(aid) in rows and rows[int(aid)].get("mb_albumid") == s.get("mbid"))  # fmt: skip
    return {"as_is": sorted(as_is, key=lambda r: (r.get("albumartist") or "", r.get("album") or "")),
            "suspects": sus,
            "parts": sorted(parts, key=lambda s: (s.get("albumartist") or "", s.get("album") or "")),
            "progress": {"checked": current, "matched": total,
                         "errors": sum(1 for s in state.values() if s.get("error")),
                         "task": open_task(conn) if conn is not None else None}}  # fmt: skip


def queue(conn, again: bool = False, who: str = "") -> int:
    return tasks.enqueue(conn, KIND, {"again": bool(again)}, who=who)
