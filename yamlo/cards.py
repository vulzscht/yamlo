"""Review cards for parked albums.

An album the tagger did not take waits in the inbox; its artist's
`parked.tsv` says which folder went where. The Review page shows cards, so
each such folder needs one. `make` writes the missing ones, from the parked
lists, and queues an `identify` task that finds their releases:
- the artist task does it for its artist, once its albums are parked;
- task kind `cards` ({} or {"artist": name}) does it for every artist, on a
  schedule or from the Review page.
A waiting card that was never looked up (MusicBrainz was busy, say) is
handed to the next identification too.

A folder gets a card while it holds audio and lies in the inbox. A card it
has already is left as it is, whatever its status, but for one: a card that
is gone, or was done with before its folder was parked again, waits once
more, with a result that says so.

The card's facts are what the folder itself says (files, formats, size,
tags, the names in its cue and rip log), and `found`: the releases the
scans' barcodes and catalogue numbers named when the artist was imported
(identify2.tsv), which the identification counts as evidence; and `held`, why
the import left the folder to a person (held.tsv). Such a card is never
picked automatically.
"""

import glob
import json
import os
import re
from collections import Counter
from datetime import UTC, datetime

from . import db, review, tasks
from .identify.facts import folder_facts
from .library_files import has_audio
from .picks import read_tsv, under
from .pipeline import read_held, work_dir
from .text import AUDIO_EXTS, SKIP_DIRS, decode_text, ext_of, junk_name

KIND = "cards"
SCHEDULE_MINUTES = 6 * 60
NAMES_KEPT = 400
# the scans named these releases, not only failed to rule them out
SCANS_SAY = re.compile(r"scan barcode matches [1-9]|scans pick [1-9]|(?:catno|barcode) of \w+ (?:printed )?on ")


def configured(settings) -> bool:
    return bool(settings.inbox_dir)


def parked(settings, artist: str | None = None) -> list[dict]:
    """Every album the parked lists put in the inbox that is still there:
    {"folder", "source", "artist", "at"}; the latest row of a folder."""
    if not settings.inbox_dir:
        return []
    inbox = str(settings.inbox_dir)
    name = glob.escape(artist) if artist else "*"
    out = {}
    for path in sorted(glob.glob(os.path.join(glob.escape(work_dir(settings)), name, "parked.tsv"))):
        for r in read_tsv(path):
            if len(r) >= 4 and r[1] == "album" and under(r[3], inbox) and r[3] != inbox:
                out[r[3]] = {"folder": r[3], "source": r[2], "at": r[0],
                             "artist": os.path.relpath(r[3], inbox).split(os.sep)[0],
                             "state": os.path.dirname(path)}  # fmt: skip
    return [x for x in out.values() if has_audio(x["folder"])]


def _hints(folder: str) -> list[dict]:
    """What the rip files call the album: each cue's own lines (before its
    first track), and a rip log's "Artist / Album" line."""
    out = []
    for dp, dns, fns in os.walk(folder):
        dns[:] = sorted(d for d in dns if d not in SKIP_DIRS and not d.startswith((".", "@")))
        for f in sorted(fns):
            if ext_of(f) not in ("cue", "log") or junk_name(f):
                continue
            try:
                with open(os.path.join(dp, f), "rb") as fh:
                    text, _ = decode_text(fh.read(64 << 10))
            except OSError:
                continue
            on = os.path.relpath(os.path.join(dp, f), folder)
            lines = [x.strip("\ufeff \t\r") for x in text.splitlines()]
            if ext_of(f) == "cue":
                head = []
                for x in lines:
                    if x.startswith(("FILE", "TRACK")):
                        break
                    if x:
                        head.append(x)
                if head:
                    out.append({"on": on, "text": "\n".join(head[:20])})
            else:
                said = next((x for x in lines[:12] if " / " in x and ":" not in x), "")
                if said:
                    out.append({"on": f"rip log {on}", "text": said})
    return out[:20]


def _found(state: str, source: str) -> list[str]:
    """The releases the album's scans named when its artist was imported."""
    row = next((r for r in read_tsv(os.path.join(state, "beets", "identify2.tsv")) if r[0] == source), None)
    if row is None or len(row) < 5 or not SCANS_SAY.search(row[4]):
        return []
    return row[2].split()


def facts(folder: str) -> dict:
    """What a card shows of its folder, read from the folder."""
    files = folder_facts(folder)["files"]
    size = 0
    for dp, dns, fns in os.walk(folder):
        dns[:] = [d for d in dns if d not in SKIP_DIRS]
        for f in fns:
            if ext_of(f) in AUDIO_EXTS and not junk_name(f):
                size += os.path.getsize(os.path.join(dp, f))
    discs = len({f["p"].rpartition("#")[0] for f in files if f.get("image")})
    out = {"files": len(files), "formats": sorted({f["ext"] for f in files}), "size_mb": round(size / 1e6, 1),
           **({"discs": discs} if discs else {}),
           "file_names": [f["p"] for f in files][:NAMES_KEPT], "name_hints": _hints(folder)}  # fmt: skip
    album = Counter(f["album"] for f in files if f.get("album")).most_common(1)
    if album:
        out["tag_album"] = album[0][0]
        who = Counter(f.get("albumartist") or f.get("artist") for f in files if f.get("album") == album[0][0])
        out["tag_artist"] = who.most_common(1)[0][0] or ""
    return out


def _ended(conn, aid: str) -> datetime | None:
    """When the card's final result came; None when it has none."""
    res = conn.execute("SELECT status, at FROM results WHERE album_id = ? ORDER BY id DESC LIMIT 1", (aid,)).fetchone()
    if res is None or res["status"] not in review.FINAL:
        return None
    return review.when(res["at"]) or datetime.min.replace(tzinfo=UTC)


def missing(conn, settings, artist: str | None = None) -> list[dict]:
    """The parked albums without a card, or back after theirs was done with."""
    out = []
    for p in parked(settings, artist):
        row = conn.execute("SELECT id, status FROM albums WHERE folder = ?", (p["folder"],)).fetchone()
        if row is not None:
            ended, then = _ended(conn, row["id"]), review.when(p["at"])
            if row["status"] != "gone" and not (ended and then and then > ended):
                continue
        out.append(p)
    return out


def unasked(conn, artist: str | None = None) -> list[str]:
    """Waiting cards no identification has decided on, but for those an open
    identify task names."""
    named = set()
    for t in conn.execute("SELECT args FROM tasks WHERE kind = 'identify' AND state IN ('queued', 'running')"):
        named |= set(json.loads(t["args"] or "{}").get("albums") or [])
    sql = ("SELECT id FROM albums WHERE status = 'waiting' AND json_extract(verdict, '$.kind') IS NULL"
           " AND (? IS NULL OR artist_folder = ?) ORDER BY folder")  # fmt: skip
    return [r["id"] for r in conn.execute(sql, (artist, artist)) if r["id"] not in named]


def make(conn, settings, artist: str | None = None, who: str = "", identify: bool = True) -> dict:
    """The missing cards written, and a task queued that identifies them and
    those never looked up, in one transaction: {"cards": n, "identify": task
    id or None}."""
    todo = [(p, facts(p["folder"])) for p in missing(conn, settings, artist)]
    root = str(settings.music_root)
    conn.execute("BEGIN IMMEDIATE")
    try:
        for p, f in todo:
            folder = p["folder"]
            rel = os.path.relpath(folder, root) if under(folder, root) else folder
            aid = review.ensure_album(conn, folder, rel=rel, artist_folder=p["artist"])
            f["found"] = _found(p["state"], p["source"])
            held = read_held(os.path.join(p["state"], "beets", "held.tsv")).get(p["source"])
            if held:
                f["held"] = held
                f["found"] += [i for i in held.get("candidates") or [] if i not in f["found"]]
            conn.execute("UPDATE albums SET facts = ?, verdict = '{}', version = version + 1, updated = ? WHERE id = ?",
                         (json.dumps(f, ensure_ascii=False), db.now(), aid))  # fmt: skip
            if _ended(conn, aid):
                conn.execute("INSERT INTO results (album_id, status, detail, at) VALUES (?, 'undone', ?, ?)",
                             (aid, "its folder is in the inbox again", db.now()))  # fmt: skip
            review.refresh(conn, aid)
        if todo:
            tasks.event(conn, "review cards made", who, artist=artist, cards=len(todo))
        ask = unasked(conn, artist) if identify else []
        tid = tasks.enqueue(conn, "identify", {"albums": ask}, who=who) if ask else None
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return {"cards": len(todo), "identify": tid}


def step(run: tasks.Run) -> dict:
    return make(run.conn, run.settings, run.args.get("artist"), run.task["who"])


tasks.kind(KIND, [("cards", step)])
