"""The whole-disc albums yamlo keeps itself (table `wholes`), and the views
of them the other pages use: the shapes `library` and `covers` give an album
of beets, with a negative id, `whole` set, and each track's `file` standing
for a stretch of the disc.

`discs` of a row, in order: {"disc" (its number on the page and in the cue),
"medium" (its position on the release), "file" (the disc's file in the album
folder; "" for loose tracks), "cue", "source" (the path it was imported
from), "hash" ([kind, hash] of its audio), "tracks": [{"n", "at" (its place
on the medium, from 1), "title", "artist", "start" (cue frames), "seconds",
"file" (its own, for a loose track), "recording", "track", "rg_track_gain",
"rg_track_peak"}]}. The album's own levelling is in `info` (loud.py); an
album without those keys was never measured.
"""

import json
import os

from .. import db
from .parts import FRAMES

THERE = "there"


def public(row_id: int) -> int:
    return -int(row_id)


def is_whole(album_id) -> bool:
    return int(album_id) < 0


def _row(r) -> dict:
    d = {k: r[k] for k in r.keys()}
    d["info"], d["discs"] = json.loads(d["info"] or "{}"), json.loads(d["discs"] or "[]")
    return d


def get(conn, album_id: int) -> dict | None:
    """By the public (negative) id; None when it is not there."""
    r = conn.execute("SELECT * FROM wholes WHERE id = ? AND state = ?", (-int(album_id), THERE)).fetchone()
    return _row(r) if r else None


def any_state(conn, album_id: int) -> dict | None:
    """As `get`, one that is not in the library any more too (`state`)."""
    r = conn.execute("SELECT * FROM wholes WHERE id = ?", (-int(album_id),)).fetchone()
    return _row(r) if r else None


def of_source(conn, source: str) -> dict | None:
    """The album filed from that folder: the one there, else the one last
    taken back to it."""
    rows = [_row(r) for r in conn.execute("SELECT * FROM wholes WHERE source = ? AND state IN (?, 'undone')"
                                          " ORDER BY id", (source, THERE))]  # fmt: skip
    return next((a for a in rows if a["state"] == THERE), rows[-1] if rows else None)


def gone_files(conn) -> set[str]:
    """Where the files of albums taken out again had been."""
    return {p for r in conn.execute("SELECT * FROM wholes WHERE state != ?", (THERE,)) for p in files(_row(r))}


def all_there(conn) -> list[dict]:
    return [_row(r) for r in conn.execute("SELECT * FROM wholes WHERE state = ? ORDER BY id", (THERE,))]


def by_folder(conn, folder: str) -> dict | None:
    r = conn.execute("SELECT * FROM wholes WHERE folder = ? AND state = ?", (folder, THERE)).fetchone()
    return _row(r) if r else None


def by_release(conn, release_id: str) -> list[dict]:
    if not release_id:
        return []
    return [_row(r) for r in conn.execute("SELECT * FROM wholes WHERE release_id = ? AND state = ?",
                                          (release_id, THERE))]  # fmt: skip


def save(conn, a: dict, who: str = "") -> int:
    """The album's row, by its folder; its public id."""
    t = db.now()
    conn.execute(
        """INSERT INTO wholes (folder, albumartist, album, year, release_id, artist_folder, source, state, info,
               discs, who, added, updated) VALUES (?, ?, ?, ?, ?, ?, ?, 'there', ?, ?, ?, ?, ?)
           ON CONFLICT (folder) WHERE state = 'there' DO UPDATE SET
               albumartist = excluded.albumartist, album = excluded.album,
               year = excluded.year, release_id = excluded.release_id, artist_folder = excluded.artist_folder,
               source = excluded.source, state = 'there', info = excluded.info, discs = excluded.discs,
               who = excluded.who, updated = excluded.updated""",
        (a["folder"], a["albumartist"], a["album"], a.get("year"), a.get("release_id") or "",
         a.get("artist_folder") or "", a.get("source") or "", json.dumps(a.get("info") or {}, ensure_ascii=False),
         json.dumps(a["discs"], ensure_ascii=False), who, t, t),
    )  # fmt: skip
    return public(by_folder(conn, a["folder"])["id"])


def set_state(conn, album_id: int, state: str) -> None:
    conn.execute("UPDATE wholes SET state = ?, updated = ? WHERE id = ?", (state, db.now(), -int(album_id)))


def save_levels(conn, a: dict) -> None:
    """What `loud.level` put into the album, kept."""
    conn.execute("UPDATE wholes SET info = ?, discs = ?, updated = ? WHERE id = ?",
                 (json.dumps(a["info"], ensure_ascii=False), json.dumps(a["discs"], ensure_ascii=False), db.now(),
                  a["id"]))  # fmt: skip


def files(a: dict) -> list[str]:
    """The album's audio files, in order."""
    out = []
    for d in a["discs"]:
        names = [d["file"]] if d.get("file") else [t["file"] for t in d["tracks"]]
        out += [os.path.join(a["folder"], n) for n in names]
    return out


def items(a: dict) -> list[dict]:
    """Its tracks as `library.items_of` gives an album's."""
    out = []
    for d in a["discs"]:
        for t in d["tracks"]:
            name = d.get("file") or t["file"]
            out.append({"id": len(out) + 1, "path": os.path.join(a["folder"], name), "disc": d["disc"],
                        "track": t["n"], "title": t["title"], "artist": t["artist"], "albumartist": a["albumartist"],
                        "album": a["album"], "length": t["seconds"], "format": os.path.splitext(name)[1][1:].upper(),
                        "start": (t.get("start") or 0) / FRAMES if d.get("file") else None,
                        "mb_trackid": t.get("recording") or "", "mb_albumid": a["release_id"]})  # fmt: skip
    return out


def summary(a: dict) -> dict:
    """The row `library.search` gives an album."""
    return {"id": public(a["id"]), "whole": True, "albumartist": a["albumartist"], "album": a["album"],
            "year": a["year"], "original_year": a["year"],
            "mb_albumid": "" if a["release_id"].startswith("discogs:") else a["release_id"],
            "tracks": sum(len(d["tracks"]) for d in a["discs"]), "folder": a["folder"],
            "discs": sum(bool(d.get("file")) for d in a["discs"])}  # fmt: skip


def view(a: dict) -> dict:
    """As `library.album` gives one."""
    rid = a["release_id"]
    return {**a["info"], **summary(a), "items": items(a), "source": a["source"], "added": a["added"],
            "attributes": {"discogs_release": rid.split(":", 1)[1]} if rid.startswith("discogs:") else {}}  # fmt: skip


def search(conn, query: str = "", limit: int = 100) -> list[dict]:
    """The albums whose artist, title, folder or a track's artist or title
    holds the query; a number also matches the id (with or without its sign)."""
    q = query.strip().casefold()
    out = []
    for a in all_there(conn):
        said = [a["albumartist"], a["album"], a["folder"]] + [
            x for d in a["discs"] for t in d["tracks"] for x in (t["title"], t["artist"])
        ]
        if not q or any(q in (s or "").casefold() for s in said) or q.lstrip("-") == str(a["id"]):
            out.append(summary(a))
    return sorted(out, key=lambda a: (a["albumartist"].casefold(), a["album"].casefold()))[:limit]


def cover_view(a: dict) -> dict:
    """As `covers.beets_albums` gives one: the folder's cover file is its art."""
    art = next((os.path.join(a["folder"], n) for n in ("cover.jpg", "cover.png")
                if os.path.isfile(os.path.join(a["folder"], n))), "")  # fmt: skip
    rid = a["release_id"]
    return {"id": public(a["id"]), "items": files(a), "album": a["album"], "albumartist": a["albumartist"],
            "mb_albumid": "" if rid.startswith("discogs:") else rid,
            "mb_releasegroupid": a["info"].get("releasegroup") or "", "barcode": a["info"].get("barcode") or "",
            "catalognum": a["info"].get("catno") or "", "artpath": art, "folder": a["folder"],
            "whole": True}  # fmt: skip
