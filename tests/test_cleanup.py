"""Clean-up: files the downloads have byte for byte, broken files against
their .torrent, the torrent's page without its announce address; the delete
takes exactly what was chosen, and nothing when a file, or the copy that
stays, is not as the check saw it."""

import csv
import hashlib
import json
import os
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from yamlo import cleanup, db, decode, deletes, tasks
from yamlo.web import create_app
from yamlo.worker import Worker

PIECE = 1 << 14


def bencode(v) -> bytes:
    if isinstance(v, int):
        return b"i%de" % v
    if isinstance(v, str):
        v = v.encode()
    if isinstance(v, bytes):
        return b"%d:%s" % (len(v), v)
    if isinstance(v, list):
        return b"l" + b"".join(map(bencode, v)) + b"e"
    return b"d" + b"".join(bencode(k) + bencode(v[k]) for k in sorted(v)) + b"e"


def torrent(path, name, files: list[tuple[str, bytes]], comment="https://tracker.example/topic?t=1", single=False):
    data = b"".join(b for _, b in files)
    pieces = b"".join(hashlib.sha1(data[i : i + PIECE]).digest() for i in range(0, len(data), PIECE))
    info = {"name": name, "piece length": PIECE, "pieces": pieces}
    if single:
        info["length"] = len(data)
    else:
        info["files"] = [{"path": p.split("/"), "length": len(b)} for p, b in files]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bencode({"announce": "http://t.example/announce?pk=SECRET", "comment": comment, "info": info}))


def put(path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return data


def noise(n=3 * PIECE + 100):
    return os.urandom(n)


@pytest.fixture
def s(settings, tmp_path):
    root = tmp_path / "music"
    for d in ("downloads", "library", "_work", "_torrents", "Band"):
        (root / d).mkdir(parents=True)
    s = replace(settings, music_root=root, downloads_dir=root / "downloads", library_dir=root / "library",
                torrents_dir=root / "_torrents", work_dir=root / "_work", min_free_bytes=0,
                root_skip=("downloads",))  # fmt: skip
    c = db.open_db(s.app_db)
    c.execute("INSERT INTO artists (name, status, updated) VALUES ('Band', 'stopped:decode', 'x')")
    c.execute("INSERT INTO artists (name, status, updated) VALUES ('Done', 'freed', 'x')")
    c.close()
    return s


def stopped(s, *paths, artist="Band"):
    d = s.work_dir / artist
    d.mkdir(exist_ok=True)
    with open(d / "decode.tsv", "w", newline="") as fh:
        w = csv.writer(fh, delimiter="\t")
        w.writerow(["path", "size", "codec", "verdict", "error"])
        w.writerows([str(p), p.stat().st_size, "flac", "stop", "it broke"] for p in paths)


def check(s):
    c = db.open_db(s.app_db)
    tasks.enqueue(c, cleanup.KIND, {"artist": "Band"})
    assert Worker(s, "w").run_once() == "done"
    r = c.execute("SELECT * FROM cleanups WHERE artist = 'Band'").fetchone()
    c.close()
    return json.loads(r["result"]), json.loads(r["summary"])


def plan(s, same=False, broken=None):
    c = db.open_db(s.app_db)
    cleanup.choose(c, "Band", same, broken or {})
    t = tasks.enqueue(c, "delete-plan", {"kind": cleanup.DELETE, "target": "Band"})
    state = Worker(s, "w").run_once()
    did = deletes.plan_task(c, t)[1]
    p = json.loads(deletes.get(c, did)["plan"]) if did else None
    note = tasks.get(c, t)["note"]
    c.close()
    return state, did, p, note


def run(s, did):
    c = db.open_db(s.app_db)
    t = tasks.enqueue(c, "delete-run", {"delete": did})
    state = Worker(s, "w").run_once()
    note = tasks.get(c, t)["note"]
    c.close()
    return state, note


def tree(top):
    return sorted(str(p.relative_to(top)) for p in top.rglob("*") if p.is_file())


def test_only_byte_identical_files_count_and_the_rest_stays(s):
    band, down = s.music_root / "Band", s.downloads_dir / "New"
    a = put(band / "Old" / "a.flac", noise())
    put(down / "x" / "renamed.flac", a)
    put(band / "Old" / "scan.jpg", b"jpg" * 9)
    put(down / "scan.jpg", b"jpg" * 9)
    b = put(band / "Old" / "b.flac", noise())
    put(down / "b.flac", b[:-1] + bytes([b[-1] ^ 1]))  # the same name and size, one bit apart
    put(band / "Old" / "empty.txt", b"")
    put(down / "empty.txt", b"")
    put(band / "Old" / "r.torrent", b"d1:ai1ee")
    put(down / "r.torrent", b"d1:ai1ee")
    put(band / "Linked" / "c.flac", noise())
    os.link(band / "Linked" / "c.flac", down / "c.flac")
    result, summary = check(s)
    assert [os.path.basename(x["path"]) for x in result["same"]] == ["a.flac", "scan.jpg"]
    assert (summary["same"], summary["same_audio"], summary["broken"]) == (2, 1, 0)
    before = tree(down)
    state, did, p, _ = plan(s, same=True)
    assert state == "done" and any("only one" in c for c in p["checks"])
    assert run(s, did)[0] == "done"
    # a link into the downloads is no spare copy: it takes no space
    assert tree(band) == ["Linked/c.flac", "Old/b.flac", "Old/empty.txt", "Old/r.torrent"]
    assert tree(down) == before
    c = db.open_db(s.app_db)
    assert c.execute("SELECT audio_files FROM artists WHERE name = 'Band'").fetchone()[0] == 2
    assert c.execute("SELECT kind FROM tasks WHERE state = 'queued'").fetchall()[0]["kind"] == cleanup.KIND
    c.close()


@pytest.mark.parametrize("change", ["kept gone", "kept other bytes", "mine changed"])
@pytest.mark.parametrize("when", ["before the plan", "before the run"])
def test_nothing_goes_when_a_file_is_not_as_checked(s, change, when):
    band, down = s.music_root / "Band", s.downloads_dir
    a = put(band / "A" / "a.flac", noise())
    put(down / "a.flac", a)
    b = put(band / "A" / "b.flac", noise())
    put(down / "b.flac", b)
    check(s)

    def spoil():
        if change == "kept gone":
            os.unlink(down / "a.flac")
        else:
            p = down / "a.flac" if change == "kept other bytes" else band / "A" / "a.flac"
            p.write_bytes(noise(len(a)))
            os.utime(p, ns=(1, 1))

    if when == "before the plan":
        spoil()
        state, did, _, note = plan(s, same=True)
        assert (state, did) == ("stopped", None) and "check Band again" in note
    else:
        _, did, _, _ = plan(s, same=True)
        spoil()
        state, note = run(s, did)
        assert state == "stopped" and "nothing deleted" in note
    assert tree(band) == ["A/a.flac", "A/b.flac"]


def test_a_broken_file_against_its_torrent(s):
    band = s.music_root / "Band"
    good, bad, small, neighbour = noise(), noise(), noise(50), noise(200)
    lone = noise()
    torrent(
        s.torrents_dir / "1.torrent",
        "Rel",
        [("CD1/as.flac", good), ("CD1/small.flac", small), ("CD1/n.flac", neighbour), ("CD1/bad.flac", bad)],
    )
    torrent(band / "Single.torrent", "single.flac", [("", lone)], "no page here", single=True)
    d = band / "Rel" / "CD1"
    put(d / "as.flac", good)
    put(d / "small.flac", small)  # shares its only piece with its neighbours
    put(d / "n.flac", neighbour)
    put(d / "bad.flac", bad[: PIECE * 2] + b"\0" * (len(bad) - PIECE * 2))
    put(band / "loose" / "small.flac", small)  # away from its neighbours: nothing to check
    put(band / "single.flac", lone)
    put(band / "other.flac", noise())
    stopped(s, d / "as.flac", d / "small.flac", d / "bad.flac", band / "loose" / "small.flac", band / "single.flac",
            band / "other.flac")  # fmt: skip
    result, summary = check(s)
    got = {os.path.relpath(f["path"], band): f["verdict"] for b in result["broken"] for f in b["files"]}
    assert got == {"Rel/CD1/as.flac": "published", "Rel/CD1/small.flac": "published", "Rel/CD1/bad.flac": "damaged",
                   "loose/small.flac": "unknown", "single.flac": "published", "other.flac": "unknown"}  # fmt: skip
    assert (summary["published"], summary["damaged"], summary["unknown"]) == (3, 1, 2)
    assert [(t["name"], t["url"], t["here"], t["audio"]) for t in result["torrents"]] == [
        ("Rel", "https://tracker.example/topic?t=1", 4, 4), ("single.flac", "", 1, 1)]  # fmt: skip
    assert "SECRET" not in json.dumps(result)


def test_the_page_of_a_torrent():
    url = lambda x: cleanup.source_url({b"comment": x.encode()})  # noqa: E731
    assert url("http://torrents.ru/forum/viewtopic.php?t=12") == "http://rutracker.org/forum/viewtopic.php?t=12"
    assert url("from https://a:b@site.example/x?y=1 thanks") == "https://site.example/x?y=1"
    assert url("http://site.example/announce?passkey=1") == url("javascript:alert(1)") == url("") == ""


def test_a_torrent_cannot_name_files_outside(s, tmp_path):
    (tmp_path / "secret").write_bytes(b"x" * 10)
    files = [("a/x.flac", noise(100)), ("../../secret", b"x" * 10)]
    torrent(tmp_path / "t.torrent", "T", files)
    p = s.music_root / "Band" / "a" / "x.flac"
    put(p, files[0][1])
    assert cleanup.Torrent(str(tmp_path / "t.torrent")).verdict(0, str(p)) == "unknown"


def test_the_broken_files_or_their_whole_folder(s):
    band = s.music_root / "Band"
    for f in ("One/1.flac", "One/2.flac", "One/scans/a.jpg", "One/One.torrent", "Two/1.flac", "Two/2.flac", "top.flac"):
        put(band / f, noise(500))
    stopped(s, band / "One" / "1.flac", band / "Two" / "1.flac", band / "top.flac")
    result, _ = check(s)
    assert [(b["folder"], len(b["files"]), b["audio"]) for b in result["broken"]] == [
        (".", 1, 5), ("One", 1, 2), ("Two", 1, 2)]  # fmt: skip
    c = db.open_db(s.app_db)
    for bad in ({}, {".": "folder"}, {"Three": "files"}, {"One": "all"}, {"..": "folder"}):
        with pytest.raises(ValueError):
            cleanup.choose(c, "Band", False, bad)
    c.close()
    _, did, p, _ = plan(s, broken={"One": "folder", "Two": "files"})
    assert "whole folders: 1, with 1 more audio files that may play" in p["checks"]
    assert run(s, did)[0] == "done"
    assert tree(band) == ["One/One.torrent", "Two/2.flac", "top.flac"]


def test_a_decode_list_of_another_time_is_not_trusted(s):
    band = s.music_root / "Band"
    put(band / "a.flac", noise(500))
    put(s.library_dir / "b.flac", noise(500))
    stopped(s, band / "a.flac", s.library_dir / "b.flac")
    put(band / "a.flac", noise(600))  # downloaded again since
    assert check(s)[0]["broken"] == []


def test_the_pages_and_the_api(s):
    band = s.music_root / "Band"
    a = put(band / "R <b>" / "a.flac", noise())
    put(s.downloads_dir / "a.flac", a)
    stopped(s, band / "R <b>" / "a.flac")
    torrent(s.torrents_dir / "1.torrent", "<i>R", [("a.flac", a)])
    app = TestClient(create_app(s))
    assert "not checked" in app.get("/cleanup").text and "Not checked yet" in app.get("/cleanup/Band").text
    assert [x["name"] for x in app.get("/api/v1/cleanup").json()["artists"]] == ["Band"]
    for gone in ("Done", "Nobody", "downloads"):
        assert app.get(f"/api/v1/cleanup/{gone}").status_code == 404
        assert app.post("/api/v1/cleanup", json={"artist": gone}).status_code == 404
    assert app.post("/api/v1/cleanup/Band/plan", json={"same": True}).status_code == 422  # not checked yet
    t = app.post("/api/v1/cleanup", json={}).json()["task"]
    assert app.post("/api/v1/cleanup", json={"artist": "Band"}).json()["task"] == t
    assert Worker(s, "w").run_once() == "done"
    page = app.get("/cleanup/Band").text
    assert "<b>/" not in page and "<i>R" not in page and "the downloads have the same broken file" in page
    assert "1 as in the torrent" in app.get("/cleanup").text
    assert app.post("/api/v1/cleanup/Band/plan", json={}).status_code == 422
    assert app.post("/api/v1/cleanup/Band/plan", json={"broken": {"R <b>": "all"}}).status_code == 422
    t = app.post("/api/v1/cleanup/Band/plan", json={"same": True, "broken": {"R <b>": "files"}}).json()["task"]
    assert Worker(s, "w").run_once() == "done"
    assert app.get("/deletes", params={"task": t}).status_code == 200
    d = app.get("/api/v1/deletes").json()
    assert "clean-up" in json.dumps(d) and (band / "R <b>" / "a.flac").is_file()


def test_a_wavpack_the_old_decode_could_not_read_is_tested_again(s, monkeypatch):
    from test_wv_image import wv_blocks

    band = s.music_root / "Band"
    for n in ("good.iso.wv", "bad.iso.wv"):
        put(band / n, b"\0" * 40000 + wv_blocks())
    stopped(s, band / "good.iso.wv", band / "bad.iso.wv")
    monkeypatch.setattr(decode, "check", lambda p: decode.Result(p, 1, "wavpack", ok="good" in p))
    c = db.open_db(s.app_db)
    assert [a["stops"] for a in cleanup.artists(c, s)] == [2]
    result, summary = check(s)
    assert [os.path.basename(f["path"]) for b in result["broken"] for f in b["files"]] == ["bad.iso.wv"]
    assert summary["broken"] == 1 and [a["stops"] for a in cleanup.artists(c, s)] == [1]
    c.close()
