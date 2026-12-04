"""The review state: cards, candidates, picks and results from an earlier
tool's files, the ids it used, and each card's status."""

import csv
import json

from yamlo import db, review


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def fixture(tmp_path):
    work = tmp_path / "work"
    inbox = tmp_path / "inbox"
    folders = {n: inbox / "A" / n for n in ("Waits", "Picked", "Done", "Undone", "Failed", "Skipped")}
    for f in folders.values():
        f.mkdir(parents=True)
    cand = {"mbid": "r1", "pct": 98.0, "album": "X", "tracks": 8, "scan_match": {"how": "catno", "text": "C-1"},
            "in_library": []}  # fmt: skip
    cards = [{"folder": str(f), "rel": f"inbox/A/{n}", "artist_folder": "A", "name": n, "files": 8,
              "candidates": [cand, {"mbid": "r2", "pct": 80.0}], "recommendation": "3",
              "auto_pick": {"mbid": "r1", "why": "cat. no."} if n == "Waits" else None, "nfo": "x"}
             for n, f in folders.items()]  # fmt: skip
    write(work / "review.json", json.dumps(cards))
    rows = [["time", "folder", "mbid", "status", "files", "detail"],
            ["2026-01-01T10:00:00", str(folders["Done"]), "r1", "imported", "8", "8 verified"],
            ["2026-01-01T10:00:00", str(folders["Undone"]), "r1", "imported", "8", "8 verified"],
            ["2026-01-02T10:00:00", str(folders["Undone"]), "r1", "undone", "8", "taken back"],
            ["2026-01-01T10:00:00", str(folders["Failed"]), "r1", "failed", "", "beet exited 1"],
            ["2025-12-01T10:00:00", "/elsewhere/Old Album", "r9", "imported", "10", "10 verified"]]  # fmt: skip
    with open(work / "picks-done.tsv", "w", encoding="utf-8", newline="") as fh:
        csv.writer(fh, delimiter="\t").writerows(rows)
    write(work / "picks.tsv", f"{folders['Picked']}\tdiscogs:123\n")
    pages = tmp_path / "page" / "docs"
    write(pages / "a.json", json.dumps({"data": {"folder": str(folders["Skipped"]), "kind": "skip",
                                                 "at": "2026-01-03T00:00:00Z"}}))  # fmt: skip
    # 2026-01-03, newer than the failure
    write(
        pages / "b.json",
        json.dumps(
            {
                "folder": str(folders["Failed"]),
                "kind": "release",
                "mbid": "r2",
                "summary": "X · 1990",
                "at": 1767398400000,
            }
        ),
    )
    write(pages / "c.json", json.dumps({"folder": "double:r5", "kind": "keep", "keep": [1], "drop": [2]}))
    return work, tmp_path / "page", folders


def test_import_keeps_ids_and_derives_each_status(tmp_path):
    work, page, folders = fixture(tmp_path)
    conn = db.open_db(tmp_path / "app.db")
    dry = review.import_review(conn, str(work), str(page))
    assert dry["cards in review.json"] == 6 and dry["cards in all"] == 7
    assert conn.execute("SELECT COUNT(*) FROM albums").fetchone()[0] == 0
    counts = review.import_review(conn, str(work), str(page), apply=True)
    st = {r["name"]: r["status"] for r in conn.execute("SELECT name, status FROM albums")}
    assert st == {"Waits": "waiting", "Picked": "picked", "Done": "imported", "Undone": "waiting",
                  "Failed": "picked", "Skipped": "skipped", "Old Album": "imported"}, st  # fmt: skip
    assert counts["page picks that are not a card's (doubles decisions)"] == 1
    aid = review.album_id(str(folders["Waits"]))
    a = conn.execute("SELECT * FROM albums WHERE id = ?", (aid,)).fetchone()
    assert json.loads(a["verdict"])["auto_pick"]["mbid"] == "r1" and json.loads(a["facts"])["nfo"] == "x"
    cands = conn.execute("SELECT * FROM candidates WHERE album_id = ? ORDER BY rank", (aid,)).fetchall()
    assert [c["release_id"] for c in cands] == ["r1", "r2"]
    assert json.loads(cands[0]["evidence"]) == {"scan_match": {"how": "catno", "text": "C-1"}}
    p = conn.execute("SELECT kind, value, who FROM picks WHERE album_id = ?",
                     (review.album_id(str(folders["Picked"])),)).fetchone()  # fmt: skip
    assert (p["kind"], p["value"], p["who"]) == ("discogs", "123", "picks.tsv")


def test_import_again_changes_nothing(tmp_path):
    work, page, folders = fixture(tmp_path)
    conn = db.open_db(tmp_path / "app.db")
    review.import_review(conn, str(work), str(page), apply=True)
    snap = lambda t: sorted(tuple(r) for r in conn.execute(f"SELECT * FROM {t}"))  # noqa: E731
    before = {t: snap(t) for t in ("candidates", "picks")}
    n_results = conn.execute("SELECT COUNT(*) FROM results").fetchone()[0]
    versions = dict(conn.execute("SELECT id, version FROM albums").fetchall())
    review.import_review(conn, str(work), str(page), apply=True)
    assert {t: snap(t) for t in ("candidates", "picks")} == before
    assert conn.execute("SELECT COUNT(*) FROM results").fetchone()[0] == n_results == 5
    assert dict(conn.execute("SELECT id, version FROM albums").fetchall()) == versions


def test_a_folder_that_went_away_is_gone(tmp_path):
    work, page, folders = fixture(tmp_path)
    folders["Waits"].rmdir()
    conn = db.open_db(tmp_path / "app.db")
    review.import_review(conn, str(work), str(page), apply=True)
    assert conn.execute("SELECT status FROM albums WHERE name = 'Waits'").fetchone()[0] == "gone"


def test_times_from_each_source():
    assert review.when("2026-01-01T10:00:00").isoformat() == "2026-01-01T10:00:00+00:00"
    assert review.when("2026-01-01T10:00:00Z") == review.when("2026-01-01T10:00:00")
    assert review.when(1767398400000).isoformat() == "2026-01-03T00:00:00+00:00"
    assert review.when("not a time") is None
