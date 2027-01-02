"""yamlo's own database: one SQLite file in WAL mode, shared by the web
process and the worker. Migrations are numbered and applied once, in order.

Every timestamp is UTC (ISO 8601 with +00:00): one clock for every process
and every reader."""

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

MIGRATIONS = [
    # 1: tasks, their steps, and the workers' heartbeats
    """
    CREATE TABLE tasks (
        id INTEGER PRIMARY KEY,
        kind TEXT NOT NULL,
        args TEXT NOT NULL DEFAULT '{}',
        state TEXT NOT NULL DEFAULT 'queued'
            CHECK (state IN ('queued', 'running', 'done', 'failed', 'stopped')),
        step TEXT,
        error TEXT,
        worker TEXT,
        created TEXT NOT NULL,
        updated TEXT NOT NULL
    );
    CREATE INDEX tasks_state ON tasks (state, id);
    CREATE TABLE task_steps (
        task_id INTEGER NOT NULL REFERENCES tasks (id),
        step TEXT NOT NULL,
        result TEXT NOT NULL DEFAULT '{}',
        finished TEXT NOT NULL,
        PRIMARY KEY (task_id, step)
    );
    CREATE TABLE workers (
        name TEXT PRIMARY KEY,
        seen TEXT NOT NULL
    );
    """,
    # 2: the artist queue, who asked for a task, a stop between steps, and
    # one row per action a person or the worker took
    """
    CREATE TABLE artists (
        name TEXT PRIMARY KEY,
        status TEXT NOT NULL DEFAULT 'queued',
        audio_files INTEGER,
        size_bytes INTEGER,
        images INTEGER,
        note TEXT NOT NULL DEFAULT '',
        source TEXT NOT NULL DEFAULT 'scan',
        source_row TEXT NOT NULL DEFAULT '{}',
        task_id INTEGER REFERENCES tasks (id),
        updated TEXT NOT NULL
    );
    CREATE INDEX artists_status ON artists (status, size_bytes);
    ALTER TABLE tasks ADD COLUMN who TEXT NOT NULL DEFAULT '';
    ALTER TABLE tasks ADD COLUMN stop_requested INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE tasks ADD COLUMN note TEXT NOT NULL DEFAULT '';
    CREATE TABLE events (
        id INTEGER PRIMARY KEY,
        ts TEXT NOT NULL,
        who TEXT NOT NULL DEFAULT '',
        kind TEXT NOT NULL,
        task_id INTEGER,
        artist TEXT,
        detail TEXT NOT NULL DEFAULT '{}'
    );
    CREATE INDEX events_artist ON events (artist, id);
    CREATE TABLE app_settings (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );
    """,
    # 3: the review: a card per album folder waiting for a decision, the
    # releases it may be, the pick made for it, and what each import did
    """
    CREATE TABLE albums (
        id TEXT PRIMARY KEY,
        folder TEXT NOT NULL UNIQUE,
        rel TEXT NOT NULL DEFAULT '',
        artist_folder TEXT NOT NULL DEFAULT '',
        name TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'waiting',
        facts TEXT NOT NULL DEFAULT '{}',
        verdict TEXT NOT NULL DEFAULT '{}',
        version INTEGER NOT NULL DEFAULT 1,
        updated TEXT NOT NULL
    );
    CREATE INDEX albums_status ON albums (status, artist_folder);
    CREATE INDEX albums_artist ON albums (artist_folder, rel);
    CREATE TABLE candidates (
        album_id TEXT NOT NULL REFERENCES albums (id),
        source TEXT NOT NULL,
        release_id TEXT NOT NULL,
        rank INTEGER NOT NULL,
        fields TEXT NOT NULL DEFAULT '{}',
        evidence TEXT NOT NULL DEFAULT '{}',
        PRIMARY KEY (album_id, source, release_id)
    );
    CREATE TABLE picks (
        album_id TEXT PRIMARY KEY REFERENCES albums (id),
        kind TEXT NOT NULL CHECK (kind IN ('release', 'discogs', 'bandcamp', 'manual', 'skip')),
        value TEXT NOT NULL DEFAULT '',
        auto INTEGER NOT NULL DEFAULT 0,
        summary TEXT NOT NULL DEFAULT '',
        who TEXT NOT NULL DEFAULT '',
        at TEXT NOT NULL
    );
    CREATE TABLE results (
        id INTEGER PRIMARY KEY,
        album_id TEXT NOT NULL REFERENCES albums (id),
        task_id INTEGER,
        status TEXT NOT NULL,
        value TEXT NOT NULL DEFAULT '',
        files INTEGER,
        detail TEXT NOT NULL DEFAULT '',
        at TEXT NOT NULL
    );
    CREATE INDEX results_album ON results (album_id, id);
    """,
    # 4: an Idempotency-Key sent with a request that creates a task, and the
    # task it created: the same key again returns that task
    """
    CREATE TABLE idempotency (
        key TEXT PRIMARY KEY,
        route TEXT NOT NULL,
        task_id INTEGER NOT NULL REFERENCES tasks (id),
        who TEXT NOT NULL DEFAULT '',
        at TEXT NOT NULL
    );
    """,
    # 5: agent tokens, stored as their sha256 only
    """
    CREATE TABLE tokens (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        sha256 TEXT NOT NULL UNIQUE,
        scope TEXT NOT NULL CHECK (scope IN ('read', 'write')),
        created TEXT NOT NULL,
        who TEXT NOT NULL DEFAULT '',
        last_used TEXT,
        revoked TEXT
    );
    """,
    # 6: phase 4 -- deletes a person runs (planned first, with their exact
    # list), doubles and their decisions, the cover review, and schedules
    """
    CREATE TABLE deletes (
        id INTEGER PRIMARY KEY,
        kind TEXT NOT NULL,
        target TEXT NOT NULL,
        plan TEXT NOT NULL DEFAULT '{}',
        files INTEGER NOT NULL DEFAULT 0,
        bytes INTEGER NOT NULL DEFAULT 0,
        state TEXT NOT NULL DEFAULT 'planned'
            CHECK (state IN ('planned', 'running', 'ran', 'failed', 'cancelled', 'nothing')),
        planned_by TEXT NOT NULL DEFAULT '',
        planned_at TEXT NOT NULL,
        ran_by TEXT NOT NULL DEFAULT '',
        ran_at TEXT,
        result TEXT NOT NULL DEFAULT '{}'
    );
    CREATE INDEX deletes_state ON deletes (state, id);
    CREATE TABLE doubles (
        id INTEGER PRIMARY KEY,
        mbid TEXT NOT NULL,
        source TEXT NOT NULL DEFAULT 'plan',
        copies TEXT NOT NULL DEFAULT '[]',
        verdict TEXT NOT NULL DEFAULT '',
        keep TEXT NOT NULL DEFAULT '',
        note TEXT NOT NULL DEFAULT '',
        decision TEXT NOT NULL DEFAULT '{}',
        decided_by TEXT NOT NULL DEFAULT '',
        decided_at TEXT,
        state TEXT NOT NULL DEFAULT 'open',
        version INTEGER NOT NULL DEFAULT 1,
        updated TEXT NOT NULL
    );
    CREATE INDEX doubles_mbid ON doubles (mbid);
    CREATE INDEX doubles_state ON doubles (state);
    CREATE TABLE covers (
        album_id INTEGER PRIMARY KEY,
        path TEXT NOT NULL DEFAULT '',
        problems TEXT NOT NULL DEFAULT '[]',
        candidates TEXT NOT NULL DEFAULT '[]',
        decision TEXT NOT NULL DEFAULT '{}',
        state TEXT NOT NULL DEFAULT 'open',
        version INTEGER NOT NULL DEFAULT 1,
        updated TEXT NOT NULL
    );
    CREATE INDEX covers_state ON covers (state);
    CREATE TABLE schedules (
        name TEXT PRIMARY KEY,
        task_kind TEXT NOT NULL,
        args TEXT NOT NULL DEFAULT '{}',
        every_minutes INTEGER NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1,
        last_run TEXT
    );
    """,
    # 7: where every imported file is now, per artist (audit)
    """
    CREATE TABLE audits (
        artist TEXT PRIMARY KEY,
        summary TEXT NOT NULL DEFAULT '{}',
        trail TEXT NOT NULL DEFAULT '{}',
        version INTEGER NOT NULL DEFAULT 1,
        updated TEXT NOT NULL
    );
    """,
    # folders put in the play folder as they are ("just play"); name: the
    # path under it. A removed one stays, so its marker does not bring it back
    """
    CREATE TABLE plays (
        name TEXT PRIMARY KEY,
        source TEXT NOT NULL,
        state TEXT NOT NULL,
        summary TEXT NOT NULL DEFAULT '{}',
        who TEXT NOT NULL DEFAULT '',
        updated TEXT NOT NULL
    );
    """,
    # the one album artist a played folder was given; '' is as credited
    """
    ALTER TABLE plays ADD COLUMN album_artist TEXT NOT NULL DEFAULT '';
    """,
    # what can go from an artist's folder before its import (cleanup);
    # choice: what the person took of it, for the delete's plan
    """
    CREATE TABLE cleanups (
        artist TEXT PRIMARY KEY,
        summary TEXT NOT NULL DEFAULT '{}',
        result TEXT NOT NULL DEFAULT '{}',
        choice TEXT NOT NULL DEFAULT '{}',
        task_id INTEGER,
        updated TEXT NOT NULL
    );
    """,
    # the downloads against an artist's releases (bring); also: folders of
    # the downloads added by hand; aside: {old release set aside: its tracks
    # that nothing else has}
    """
    CREATE TABLE brings (
        artist TEXT PRIMARY KEY,
        summary TEXT NOT NULL DEFAULT '{}',
        result TEXT NOT NULL DEFAULT '',
        also TEXT NOT NULL DEFAULT '[]',
        aside TEXT NOT NULL DEFAULT '{}',
        task_id INTEGER,
        updated TEXT NOT NULL
    );
    """,
    # copies of one album in the downloads, measured (copies.py). key: the
    # files and the stretches of them; result: range, clipped, master per copy
    """
    CREATE TABLE sounds (
        key TEXT PRIMARY KEY,
        result TEXT NOT NULL,
        updated TEXT NOT NULL
    );
    """,
    # the files of the library as their rebuild records have them
    # (rebuild/save.py): what to look at again, and each one's audio
    """
    CREATE TABLE rebuild_files (
        path TEXT PRIMARY KEY,
        folder TEXT NOT NULL,
        size INTEGER NOT NULL,
        mtime INTEGER NOT NULL,
        ino INTEGER NOT NULL,
        audio INTEGER NOT NULL DEFAULT 0,
        key TEXT NOT NULL DEFAULT '',
        samples INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX rebuild_files_folder ON rebuild_files (folder);
    CREATE INDEX rebuild_files_ino ON rebuild_files (ino);
    CREATE INDEX rebuild_files_key ON rebuild_files (key);
    """,
    # the whole-disc albums (wholes/): one file per disc and a cue, which
    # beets does not hold. info: the release's details; discs: each file or
    # group of loose tracks, with its tracks. Everywhere else an album here
    # is known by the negative of its id.
    """
    CREATE TABLE wholes (
        id INTEGER PRIMARY KEY,
        folder TEXT NOT NULL,
        albumartist TEXT NOT NULL DEFAULT '',
        album TEXT NOT NULL DEFAULT '',
        year INTEGER,
        release_id TEXT NOT NULL DEFAULT '',
        artist_folder TEXT NOT NULL DEFAULT '',
        source TEXT NOT NULL DEFAULT '',
        state TEXT NOT NULL DEFAULT 'there',
        info TEXT NOT NULL DEFAULT '{}',
        discs TEXT NOT NULL DEFAULT '[]',
        who TEXT NOT NULL DEFAULT '',
        added TEXT NOT NULL,
        updated TEXT NOT NULL
    );
    CREATE UNIQUE INDEX wholes_folder ON wholes (folder) WHERE state = 'there';
    CREATE INDEX wholes_release ON wholes (release_id, state);
    """,
    # files an import leaves out: a spare copy of a track there is as FLAC
    # (spares.py), and a person's word on one ("kept": never marked again)
    """
    CREATE TABLE skips (
        path TEXT PRIMARY KEY,
        artist TEXT NOT NULL DEFAULT '',
        state TEXT NOT NULL,
        better TEXT NOT NULL DEFAULT '',
        why TEXT NOT NULL DEFAULT '',
        size INTEGER NOT NULL DEFAULT 0,
        was TEXT NOT NULL DEFAULT '',
        who TEXT NOT NULL DEFAULT '',
        updated TEXT NOT NULL
    );
    CREATE INDEX skips_artist ON skips (artist, state);
    """,
    # new and coming releases by the library's artists (releases.py), one row
    # per MusicBrainz release group; `state`: "", "hidden" or "sent" (to the
    # torrent client: `torrent` is its infohash)
    """
    CREATE TABLE new_releases (
        group_id TEXT PRIMARY KEY,
        artist TEXT NOT NULL,
        artist_ids TEXT NOT NULL DEFAULT '[]',
        credits INTEGER NOT NULL DEFAULT 1,
        title TEXT NOT NULL,
        date TEXT NOT NULL,
        type TEXT NOT NULL DEFAULT '',
        second TEXT NOT NULL DEFAULT '',
        state TEXT NOT NULL DEFAULT '',
        torrent TEXT NOT NULL DEFAULT '',
        torrent_name TEXT NOT NULL DEFAULT '',
        who TEXT NOT NULL DEFAULT '',
        seen INTEGER NOT NULL DEFAULT 0,
        updated TEXT NOT NULL
    );
    CREATE INDEX new_releases_date ON new_releases (date);
    """,
    """
    CREATE TABLE swap_folders (
        folder TEXT PRIMARY KEY,
        stamp TEXT NOT NULL,
        images TEXT NOT NULL
    );
    CREATE TABLE swaps (
        album INTEGER PRIMARY KEY,
        data TEXT NOT NULL,
        updated TEXT NOT NULL
    );
    """,
]


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def migrate(conn: sqlite3.Connection) -> int:
    """Apply the migrations not yet applied; returns the schema version."""
    conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
    row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
    have = row[0] or 0
    for version, sql in enumerate(MIGRATIONS, start=1):
        if version <= have:
            continue
        conn.execute("BEGIN IMMEDIATE")
        try:
            for statement in _statements(sql):
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version (version) VALUES (?)", (version,))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        have = version
    return have


def _statements(sql: str) -> list[str]:
    """Split a migration into statements (executescript would commit on its
    own, outside the migration's transaction)."""
    return [s.strip() for s in sql.split(";") if s.strip()]


def open_db(path: Path) -> sqlite3.Connection:
    conn = connect(path)
    migrate(conn)
    return conn
