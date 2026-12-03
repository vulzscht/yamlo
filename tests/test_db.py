from datetime import datetime

from yamlo import db


def test_migrate_is_idempotent(tmp_path):
    conn = db.connect(tmp_path / "app.db")
    v1 = db.migrate(conn)
    v2 = db.migrate(conn)
    assert v1 == v2 == len(db.MIGRATIONS)
    assert conn.execute("SELECT COUNT(*) FROM schema_version").fetchone()[0] == len(db.MIGRATIONS)


def test_wal_mode(tmp_path):
    conn = db.open_db(tmp_path / "app.db")
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_now_is_utc():
    # one clock for every process (rule 11): the offset is part of the value
    assert datetime.fromisoformat(db.now()).utcoffset().total_seconds() == 0
