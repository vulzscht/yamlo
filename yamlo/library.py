"""beets' library database, read-only.

yamlo never writes beets' database directly: beets does, through its own
commands. Here it is only read, opened with SQLite's read-only mode so a
mistake cannot change it."""

import sqlite3
from dataclasses import dataclass
from pathlib import Path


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
