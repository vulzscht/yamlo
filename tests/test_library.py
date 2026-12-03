import sqlite3

from yamlo import library


def test_counts(settings):
    s = library.stats(settings.beets_library)
    assert s.ok and s.albums == 3 and s.items == 12


def test_missing_and_unset(tmp_path):
    assert library.stats(None).ok is False
    s = library.stats(tmp_path / "nope.db")
    assert s.ok is False and s.error == "not found"


def test_not_a_beets_database(tmp_path):
    p = tmp_path / "other.db"
    sqlite3.connect(p).execute("CREATE TABLE x (y)").connection.commit()
    s = library.stats(p)
    assert s.ok is False and s.error == "OperationalError"


def test_read_only(settings):
    # the library is opened read-only: stats() must not change the file
    before = settings.beets_library.read_bytes()
    library.stats(settings.beets_library)
    assert settings.beets_library.read_bytes() == before
