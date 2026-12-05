"""beets' library database, read-only.

yamlo never writes beets' database directly: beets does, through its own
commands. Here it is only read, opened with SQLite's read-only mode so a
mistake cannot change it: the counts, a search over albums (album artist,
album, an item's artist, a file's path), and one album with its items.

beets keeps a path under its music directory relative to it (2.12 migrates
older absolute ones); the functions here take that directory as `base` and
give every path absolute."""

import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path

# the item fields an album's view shows (those the database has)
ITEM_FIELDS = ("id", "path", "disc", "track", "title", "artist", "albumartist", "album", "length", "format",
               "bitdepth", "samplerate", "bitrate", "comp", "year", "mb_trackid", "mb_releasetrackid",
               "mb_albumid", "mb_artistid", "mb_albumartistid")  # fmt: skip
# the album fields a search result shows
ALBUM_FIELDS = ("id", "albumartist", "album", "year", "original_year", "mb_albumid", "comp", "albumtype")


@dataclass(frozen=True)
class LibraryStats:
    path: str
    ok: bool
    albums: int | None = None
    items: int | None = None
    error: str | None = None


def stats(path: Path | None) -> LibraryStats:
    if path is None:
        return LibraryStats(path="", ok=False, error="no beets library configured")
    if not path.is_file():
        return LibraryStats(path=str(path), ok=False, error="not found")
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=10)
        try:
            albums = conn.execute("SELECT COUNT(*) FROM albums").fetchone()[0]
            items = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        finally:
            conn.close()
    except sqlite3.Error as e:
        # the type only: a message may carry a path or a value from the file
        return LibraryStats(path=str(path), ok=False, error=type(e).__name__)
    return LibraryStats(path=str(path), ok=True, albums=albums, items=items)


# --- albums and items ---------------------------------------------------------------------


def db_path(settings) -> Path | None:
    """beets' database as the settings name it: beets_library, else
    <beets_dir>/library.db (the layout `pipeline.make_beets` uses)."""
    if settings.beets_library:
        return Path(settings.beets_library)
    if settings.beets_dir:
        return Path(settings.beets_dir) / "library.db"
    return None


def connect_ro(path: Path | str) -> sqlite3.Connection:
    conn = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def text(v):
    """A value as JSON carries it: beets keeps paths as bytes."""
    return os.fsdecode(v) if isinstance(v, bytes) else v


def path_of(v, base: str = "") -> str:
    """A path from beets' database, absolute (relative ones are under `base`)."""
    p = text(v) or ""
    return os.path.join(base, p) if p and base and not os.path.isabs(p) else p


def stored(path: str, base: str = "") -> list[bytes]:
    """The forms a path may have in beets' database: relative to `base` (as
    beets writes it under its music directory) and absolute."""
    out = [os.fsencode(path)]
    if base and (path + os.sep).startswith(base.rstrip(os.sep) + os.sep):
        out.insert(0, os.fsencode(os.path.relpath(path, base).replace(os.sep, "/")))
    return out


def folder_of(paths: list[str]) -> str:
    """The folder an album's files share."""
    dirs = sorted({os.path.dirname(p) for p in paths})
    if not dirs:
        return ""
    return dirs[0] if len(dirs) == 1 else os.path.commonpath(dirs)


def search(conn: sqlite3.Connection, query: str = "", limit: int = 100, base: str = "") -> list[dict]:
    """Albums whose album artist, title, an item's artist or a file's path
    holds the query (case-insensitive for ASCII); a number also matches the
    album id. Each with its track count and folder."""
    acols, icols = columns(conn, "albums"), columns(conn, "items")
    where, params = "", []
    q = query.strip()
    if q:
        like = f"%{q}%"
        conds = [f"a.{c} LIKE ?" for c in ("albumartist", "album") if c in acols]
        sub = ["CAST(path AS TEXT) LIKE ?"] + [f"{c} LIKE ?" for c in ("artist",) if c in icols]
        params = [like] * len(conds) + [like] * len(sub)
        conds.append(f"a.id IN (SELECT album_id FROM items WHERE {' OR '.join(sub)})")
        if q.isdigit():
            conds.append("a.id = ?")
            params.append(int(q))
        where = " WHERE " + " OR ".join(conds)
    order = ", ".join(f"a.{c}" for c in ("albumartist", "album") if c in acols) or "a.id"
    rows = conn.execute(
        f"""SELECT a.*, s.n AS n_items, s.p AS first_path FROM albums a
            LEFT JOIN (SELECT album_id, COUNT(*) AS n, MIN(path) AS p FROM items GROUP BY album_id) s
            ON s.album_id = a.id{where} ORDER BY {order}, a.id LIMIT ?""",
        (*params, limit),
    ).fetchall()
    out = []
    for r in rows:
        d = {k: text(r[k]) for k in ALBUM_FIELDS if k in r.keys()}
        d["tracks"] = r["n_items"] or 0
        d["folder"] = os.path.dirname(path_of(r["first_path"], base)) if r["first_path"] else ""
        out.append(d)
    return out


def items_of(conn: sqlite3.Connection, album_id: int, base: str = "") -> list[dict]:
    """The album's items by disc and track, with the fields of ITEM_FIELDS
    the database has."""
    icols = columns(conn, "items")
    fields = [f for f in ITEM_FIELDS if f in icols]
    order = ", ".join(c for c in ("disc", "track") if c in icols) or "id"
    rows = conn.execute(f"SELECT {', '.join(fields)} FROM items WHERE album_id = ? ORDER BY {order}, id",
                        (album_id,)).fetchall()  # fmt: skip
    return [{k: path_of(r[k], base) if k == "path" else text(r[k]) for k in fields} for r in rows]


def album(conn: sqlite3.Connection, album_id: int, base: str = "") -> dict | None:
    """One album: its fields, folder, items and flexible attributes; None
    when beets has no such album."""
    r = conn.execute("SELECT * FROM albums WHERE id = ?", (album_id,)).fetchone()
    if r is None:
        return None
    d = {k: text(r[k]) for k in r.keys()}
    if d.get("artpath"):
        d["artpath"] = path_of(d["artpath"], base)
    d["items"] = items_of(conn, album_id, base)
    d["tracks"] = len(d["items"])
    d["folder"] = folder_of([i["path"] for i in d["items"]])
    tables = {t[0] for t in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "album_attributes" in tables:
        d["attributes"] = {a["key"]: text(a["value"]) for a in conn.execute(
            "SELECT key, value FROM album_attributes WHERE entity_id = ?", (album_id,))}  # fmt: skip
    return d
