"""ReplayGain (volume levelling) into the files beets has imported as is.

beets works the values out for every import, but writes tags only when it
matched the album: after an import as is (typed details, Discogs, Bandcamp, a
box mapped by its lengths) they are in its database alone, and a music server
reads the files. `save` writes what a file lacks from beets' row for it; a
value the file has stays. Through the guarded write: a file with another hard
link is left alone, and the audio is as it was.
"""

import os
import sqlite3
from collections.abc import Callable

from . import library
from .write import WriteRefused, guarded

FIELDS = ("rg_track_gain", "rg_track_peak", "rg_album_gain", "rg_album_peak")


def lacking(path: str, gains: dict) -> dict:
    """Of beets' values, those that the file has not."""
    from mediafile import MediaFile

    m = MediaFile(path)
    return {k: v for k, v in gains.items() if v is not None and getattr(m, k) is None}


def _set(fields: dict) -> Callable[[str], None]:
    def change(path: str) -> None:
        from mediafile import MediaFile

        m = MediaFile(path)
        for k, v in fields.items():
            setattr(m, k, v)
        m.save()

    return change


def of(conn: sqlite3.Connection, path: str, base: str = "") -> dict:
    """beets' values for a file; {} when it has no row, or no such columns."""
    have = [f for f in FIELDS if f in library.columns(conn, "items")]
    forms = library.stored(path, base)
    if not have:
        return {}
    r = conn.execute(f"SELECT {', '.join(have)} FROM items WHERE path IN ({', '.join('?' * len(forms))})",
                     forms).fetchone()  # fmt: skip
    return {k: r[k] for k in have} if r else {}


def save(beets, paths: list[str], log=None) -> tuple[int, list[str]]:
    """(files written, why others that lack a value were not)."""
    n, refused = 0, []
    if not paths or not os.path.isfile(beets.library_db):
        return n, refused
    conn = library.connect_ro(beets.library_db)
    try:
        for p in paths:
            try:
                fields = lacking(p, of(conn, p, beets.library_dir))
                if fields:
                    guarded(p, _set(fields), log)
                    n += 1
            except WriteRefused as e:
                refused.append(f"{os.path.basename(p)}: {e}")
            except Exception as e:  # noqa: BLE001 -- the album is in: levelling is no reason to fail it
                refused.append(f"{os.path.basename(p)}: {type(e).__name__}")
    finally:
        conn.close()
    return n, refused
