import sqlite3
from pathlib import Path

import pytest

from yamlo.settings import Settings


def make_beets_library(path: Path, albums: int, items_per_album: int) -> Path:
    """A database with beets' two main tables, enough for the counts."""
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE albums (id INTEGER PRIMARY KEY, album TEXT, albumartist TEXT)")
    conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, album_id INTEGER, title TEXT, path BLOB)")
    for a in range(1, albums + 1):
        conn.execute("INSERT INTO albums (id, album, albumartist) VALUES (?, ?, ?)", (a, f"Album {a}", "Artist"))
        for t in range(items_per_album):
            conn.execute(
                "INSERT INTO items (album_id, title, path) VALUES (?, ?, ?)",
                (a, f"Track {t + 1}", f"/music/a{a}/t{t}.flac".encode()),
            )
    conn.commit()
    conn.close()
    return path


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    lib = make_beets_library(tmp_path / "library.db", albums=3, items_per_album=4)
    return Settings(
        data_dir=tmp_path / "data",
        beets_library=lib,
        music_root=None,
        host="127.0.0.1",
        port=0,
        worker_stale_seconds=60,
        worker_poll_seconds=0.01,
    )
