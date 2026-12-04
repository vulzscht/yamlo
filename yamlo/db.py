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
