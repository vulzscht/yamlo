"""Covers: what is odd about each album's cover, the candidates (never a
title search), the crop of a sleeve's front panel, and the apply: the old
cover kept in artwork/, the new one embedded through the guarded write with
the audio hash unchanged, a hard-linked file left (the cover.jpg only), clear; the image route
serves nothing outside the album's folder."""

import dataclasses
import io
import json
import os
import shutil
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from test_pipeline import settings_for

from yamlo import audio, covers, db, fixtures, net, tasks, tokens
from yamlo.review import Refused
from yamlo.web import create_app
from yamlo.worker import Worker

RID = "11111111-2222-3333-4444-555555555555"
GID = "66666666-7777-8888-9999-000000000000"
needs_audio = pytest.mark.skipif(
    not all(shutil.which(t) for t in ("ffmpeg", "ffprobe", "flac")), reason="needs ffmpeg and flac (the image has them)"
)


def img(path, w, h, color=(200, 30, 30), fmt=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (w, h), color).save(path, fmt)
    return path


def beets_lib(path, albums):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE albums (id INTEGER PRIMARY KEY, album TEXT, albumartist TEXT, artpath BLOB,"
                 " mb_albumid TEXT, mb_releasegroupid TEXT, barcode TEXT, catalognum TEXT)")  # fmt: skip
    conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, album_id INTEGER, title TEXT, path BLOB)")
    for a in albums:
        art = str(a["art"]).encode() if a.get("art") else None
        conn.execute("INSERT INTO albums VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                     (a["id"], a["album"], "Artist", art, a.get("rid", ""), a.get("gid", ""),
                      a.get("barcode", ""), a.get("catno", "")))  # fmt: skip
        for p in a["items"]:
            conn.execute("INSERT INTO items (album_id, title, path) VALUES (?, ?, ?)", (a["id"], "t", str(p).encode()))
    conn.commit()
    conn.close()
    return path


def dummy_items(folder, n=1):
    folder.mkdir(parents=True, exist_ok=True)
    out = []
    for i in range(n):
        p = folder / f"0{i + 1} t.flac"
        p.write_bytes(b"not audio")
        out.append(p)
    return out


def rows(conn):
    out = {}
    for r in conn.execute("SELECT * FROM covers"):
        d = dict(r)
        d["problems"] = {p["code"]: p for p in json.loads(r["problems"])}
        d["candidates"] = json.loads(r["candidates"])
        out[r["album_id"]] = d
    return out


@pytest.fixture
def library(tmp_path):
    lib = tmp_path / "lib"
    one = lib / "One"
    img(one / "cover.jpg", 500, 500)
    img(one / "artwork" / "front.png", 400, 400)
    img(one / "Scans" / "back.jpg", 300, 300)
    img(one / "artwork" / "disc-edge.jpg", 900, 100)
    two = lib / "Two"
    img(two / "cover.jpg", 1000, 500)
    three, four = lib / "Three", lib / "One (again)"
    for d in (three, four):
        d.mkdir(parents=True)
        shutil.copy(one / "cover.jpg", d / "cover.jpg")
    six = lib / "Six"
    img(six / "cover.jpg", 400, 400)
    os.truncate(six / "cover.jpg", 21_000_000)  # sparse: over the 20 MB a server takes
    albums = [
        {"id": 1, "album": "One", "art": one / "cover.jpg", "items": dummy_items(one), "rid": RID, "gid": GID},
        {"id": 2, "album": "Two", "art": two / "cover.jpg", "items": dummy_items(two)},
        {"id": 3, "album": "Three", "art": three / "cover.jpg", "items": dummy_items(three)},
        {"id": 4, "album": "ONE", "art": four / "cover.jpg", "items": dummy_items(four)},
        {"id": 5, "album": "Five", "items": dummy_items(lib / "Five")},
        {"id": 6, "album": "Six", "art": six / "cover.jpg", "items": dummy_items(six)},
    ]
    s = settings_for(tmp_path, beets_library=beets_lib(tmp_path / "library.db", albums))
    return s, lib


def scan(s, caa=False):
    w = Worker(s, name="w")
    tasks.enqueue(w.conn, covers.SCAN, {"caa": caa}, who="alice")
    assert w.run_once() == "done"
    return w


# --- detection ---------------------------------------------------------------------------------------


def test_scan_finds_the_odd_covers_and_offers_candidates(library):
    s, lib = library
    w = scan(s)
    r = rows(w.conn)
    assert set(r[1]["problems"]) == {"same-image"}
    assert set(r[2]["problems"]) == {"non-square"} and r[2]["problems"]["non-square"]["detail"] == "1000x500, 2.00"
    # the same image on albums of other titles; the same title does not count
    assert r[1]["problems"]["same-image"]["albums"] == [3]
    assert r[3]["problems"]["same-image"]["albums"] == [1, 4]
    assert r[4]["problems"]["same-image"]["albums"] == [3]
    assert set(r[5]["problems"]) == {"no-cover"} and r[5]["problems"]["no-cover"]["detail"] == "none set"
    assert "oversize" in r[6]["problems"]
    assert r[2]["state"] == "odd" and r[5]["state"] == "odd"
    # candidates: the current first, the folder's images with artwork/ first, then the CAA by the release
    c1 = r[1]["candidates"]
    assert c1[0]["kind"] == "current" and c1[0]["path"] == "cover.jpg" and c1[0]["width"] == 500
    local = [c["path"] for c in c1 if c["kind"] == "local"]
    assert local == ["artwork/disc-edge.jpg", "artwork/front.png", "Scans/back.jpg"]
    assert next(c for c in c1 if c["path"] == "artwork/disc-edge.jpg")["flag"]
    assert [c["kind"] for c in c1 if c["kind"].startswith("caa")] == ["caa-release", "caa-group"]
    assert next(c for c in c1 if c["kind"] == "caa-release")["url"].endswith(f"/release/{RID}/front")
    # a 2:1 cover is offered cropped to its front panel, both sides
    crops = [(c["side"], c["width"], c["height"]) for c in r[2]["candidates"] if c["kind"] == "crop"]
    assert crops == [("left", 500, 500), ("right", 500, 500)]
    # nothing searches by title: no candidate without a folder path or a release id
    for row in r.values():
        for c in row["candidates"][1:]:
            assert c.get("path") or RID in c.get("url", "") or GID in c.get("url", "")
    # a scan again changes nothing
    versions = {k: v["version"] for k, v in r.items()}
    scan(s)
    assert {k: v["version"] for k, v in rows(w.conn).items()} == versions


class FakeCAA:
    requests = cached = 0

    def exists(self, url):
        self.requests += 1
        return "release-group" in url


def test_the_caa_step_flags_a_release_without_a_front(library, monkeypatch):
    s, _ = library
    monkeypatch.setattr(covers, "client_for", lambda settings: FakeCAA())
    w = scan(s, caa=True)
    r = rows(w.conn)[1]
    assert r["problems"]["no-caa-front"]["detail"] == "none for the release; the release group has one"
    kinds = {c["kind"]: c for c in r["candidates"]}
    assert "caa-release" not in kinds and kinds["caa-group"]["checked"] is True
    # the next local scan keeps what the CAA said
    scan(s)
    assert "no-caa-front" in rows(w.conn)[1]["problems"]


def test_head_through_the_client_is_cached(tmp_path):
    seen = []

    class H(BaseHTTPRequestHandler):
        def do_HEAD(self):
            seen.append(self.path)
            self.send_response(307 if self.path == "/yes" else 404)
            self.send_header("Location", "http://127.0.0.1:1/elsewhere")
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}"
        c = net.Client(user_agent="yamlo-test/0", cache_dir=tmp_path / "cache", sleep=lambda s: None)
        assert c.exists(url + "/yes") is True and c.exists(url + "/no") is False
        assert c.exists(url + "/yes") is True and c.exists(url + "/no") is False
        assert seen == ["/yes", "/no"] and c.cached == 2
    finally:
        srv.shutdown()


# --- the crop and the new image ----------------------------------------------------------------------


def test_crop_geometry_and_the_new_image():
    assert covers.crop_box(2000, 1000, "left") == (60, 0, 1060, 1000)
    assert covers.crop_box(2000, 1000, "right") == (1000, 0, 2000, 1000)
    assert covers.crop_box(1050, 1000, "left") == (60, 0, 1050, 1000)  # never past the edge
    sleeve = Image.new("RGB", (2000, 1000), (255, 0, 0))
    sleeve.paste((0, 0, 255), (1000, 0, 2000, 1000))
    buf = io.BytesIO()
    sleeve.save(buf, "PNG")
    for side, colour in (("left", 0), ("right", 2)):
        out = Image.open(io.BytesIO(covers.prepare(buf.getvalue(), side)))
        assert out.format == "JPEG" and out.size == (1000, 1000)
        assert max(range(3), key=lambda i: out.getpixel((500, 500))[i]) == colour
    big = io.BytesIO()
    Image.new("RGB", (4000, 3000)).save(big, "PNG")
    assert Image.open(io.BytesIO(covers.prepare(big.getvalue()))).size == (3000, 2250)
    small = io.BytesIO()
    Image.new("RGB", (600, 600)).save(small, "JPEG", quality=80)
    assert covers.prepare(small.getvalue()) == small.getvalue()  # a JPEG that fits is kept byte for byte
    with pytest.raises(tasks.Stopped):
        covers.prepare(b"not an image")
    # a square a person drew
    out = Image.open(io.BytesIO(covers.prepare(buf.getvalue(), box=[1200, 100, 1900, 800])))
    assert out.size == (700, 700) and max(range(3), key=lambda i: out.getpixel((350, 350))[i]) == 2
    with pytest.raises(tasks.Stopped, match="outside the image"):
        covers.prepare(buf.getvalue(), box=[1500, 0, 2500, 1000])
    assert covers.check_box(["0", 0, 400, 410]) == [0, 0, 400, 410]
    assert covers.check_box([0, 0, 786, 600]) == [0, 0, 786, 600]  # a front that is not square (1.31)
    assert covers.check_box([0, 0, 800, 400]) == [0, 0, 800, 400]  # 2:1, the longest a box may be
    for bad in (
        [0, 0, 100, 100],
        [0, 0, 900, 400],
        [0, 0, 400, 900],
        [0, 0, 1000, 299],
        [-5, 0, 395, 400],
        [0, 0, 400],
        "x",
        None,
    ):
        with pytest.raises(Refused) as e:
            covers.check_box(bad)
        assert e.value.rule == "bad-box"
    assert covers.SLEEVE[0] <= 3400 / 1476 <= covers.SLEEVE[1]  # a single's sleeve scanned with its margins
    # a sleeve scanned on its side: the front (red) on top; turned clockwise the top is on the right
    side = Image.new("RGB", (1000, 2000), (0, 0, 255))
    side.paste((255, 0, 0), (0, 0, 1000, 1000))
    tall = io.BytesIO()
    side.save(tall, "PNG")
    right, left = [1000, 0, 2000, 1000], [0, 0, 1000, 1000]
    for turn, box, colour in ((90, right, 0), (270, left, 0), (90, left, 2)):
        out = Image.open(io.BytesIO(covers.prepare(tall.getvalue(), box=box, turn=turn)))
        assert out.size == (1000, 1000) and max(range(3), key=lambda i: out.getpixel((500, 500))[i]) == colour
    assert Image.open(io.BytesIO(covers.prepare(tall.getvalue(), turn=90))).size == (2000, 1000)
    assert Image.open(io.BytesIO(covers.prepare(small.getvalue(), turn=180))).size == (600, 600)  # re-encoded, turned
    assert covers.prepare(small.getvalue(), turn=180) != small.getvalue()
    assert [covers.turn_of({"turn": x}) for x in (None, 0, "90", 270)] == [0, 0, 90, 270]
    for bad in (45, -90, 360, "x"):
        with pytest.raises(Refused) as e:
            covers.turn_of({"turn": bad})
        assert e.value.rule == "bad-turn"
    from yamlo import thumbs

    assert Image.open(io.BytesIO(thumbs.render(tall.getvalue(), 200, None, 90))).size == (200, 100)


# --- apply ---------------------------------------------------------------------------------------------


@pytest.fixture
def album(tmp_path):
    folder = tmp_path / "lib" / "Album"
    folder.mkdir(parents=True)
    tracks = []
    for i in (1, 2):
        p = folder / f"0{i} t.flac"
        fixtures.tone(p, 1.0, 440 * i, fixtures.FLAC)
        tracks.append(p)
    img(folder / "cover.jpg", 1000, 500, (10, 200, 10))
    img(folder / "artwork" / "front.png", 600, 600, (10, 10, 200))
    img(folder / "artwork" / "inlay.png", 700, 700, (200, 200, 10))
    lib = beets_lib(tmp_path / "library.db",
                    [{"id": 7, "album": "Album", "art": folder / "cover.jpg", "items": tracks}])  # fmt: skip
    s = settings_for(tmp_path, beets_library=lib)
    w = scan(s)
    return s, w, folder, tracks


def apply(w, choice, outcome="done"):
    tid = covers.queue_apply(w.conn, 7, choice, "alice")
    assert w.run_once() == outcome, tasks.get(w.conn, tid)["note"]
    return tid


def pictures(p):
    from mutagen.flac import FLAC

    return FLAC(p).pictures


@needs_audio
def test_apply_keeps_the_old_cover_and_embeds_the_new_one(album):
    s, w, folder, tracks = album
    old = (folder / "cover.jpg").read_bytes()
    hashes = [audio.audio_hash(str(t)) for t in tracks]
    apply(w, {"kind": "local", "path": "artwork/front.png"})
    new = (folder / "cover.jpg").read_bytes()
    assert Image.open(folder / "cover.jpg").format == "JPEG" and Image.open(folder / "cover.jpg").size == (600, 600)
    assert (folder / "artwork" / "cover (replaced, was the cover).jpg").read_bytes() == old
    assert (folder / "artwork" / "front.png").exists()  # the source stays
    for t, h in zip(tracks, hashes, strict=True):
        pics = pictures(t)
        assert len(pics) == 1 and pics[0].data == new and pics[0].type == 3
        assert audio.audio_hash(str(t)) == h
    writes = w.conn.execute("SELECT detail FROM events WHERE kind = 'write'").fetchall()
    assert len(writes) == 2 and all(json.loads(e["detail"])["op"] == "cover" for e in writes)
    r = rows(w.conn)[7]
    assert r["state"] == "applied" and r["problems"] == {}
    d = json.loads(r["decision"])
    assert d["who"] == "alice" and d["problems_at"] == ["non-square"] and d["result"]["embedded"] == 2
    assert d["result"]["beets_artpath"] == "unchanged"
    # again: the replaced cover gets a numbered name, nothing is overwritten
    apply(w, {"kind": "local", "path": "artwork/inlay.png"})
    assert (folder / "artwork" / "cover (replaced, was the cover) 2.jpg").read_bytes() == new
    assert not list(folder.glob(".*yamlo*")) and not os.path.exists(os.path.join(s.work_dir, "lock"))


@needs_audio
def test_a_drawn_square_is_cut_from_the_image_and_the_image_is_not_touched(album):
    s, w, folder, tracks = album
    src = folder / "artwork" / "inlay.png"
    before = (src.read_bytes(), os.stat(src).st_mtime_ns)
    apply(w, {"kind": "crop", "path": "artwork/inlay.png", "box": [100, 50, 500, 450]})
    assert (src.read_bytes(), os.stat(src).st_mtime_ns) == before
    assert Image.open(folder / "cover.jpg").size == (400, 400)
    assert len(pictures(tracks[0])) == 1
    assert json.loads(rows(w.conn)[7]["decision"])["choice"]["box"] == [100, 50, 500, 450]
    # a scan on its side, turned, then cropped: still only read
    apply(w, {"kind": "crop", "path": "artwork/inlay.png", "box": [0, 0, 400, 400], "turn": 90})
    assert (src.read_bytes(), os.stat(src).st_mtime_ns) == before
    assert json.loads(rows(w.conn)[7]["decision"])["choice"]["turn"] == 90
    # a box of any shape: the album stays decided, not odd for the shape a person chose
    apply(w, {"kind": "crop", "path": "artwork/inlay.png", "box": [0, 100, 700, 600]})
    assert Image.open(folder / "cover.jpg").size == (700, 500)
    r = rows(w.conn)[7]
    assert "non-square" in json.loads(r["decision"])["problems_at"] and r["state"] == "applied"
    # 2 px past the edge (the page's rounding): moved back inside, the size kept
    apply(w, {"kind": "crop", "path": "artwork/inlay.png", "box": [302, 0, 702, 400]})
    assert Image.open(folder / "cover.jpg").size == (400, 400)
    # past the image's edge: stopped before anything changed
    cover = (folder / "cover.jpg").read_bytes()
    tid = apply(w, {"kind": "crop", "path": "artwork/inlay.png", "box": [400, 0, 800, 400]}, outcome="stopped")
    assert "outside the image" in tasks.get(w.conn, tid)["note"]
    assert (folder / "cover.jpg").read_bytes() == cover and (src.read_bytes(), os.stat(src).st_mtime_ns) == before


@needs_audio
def test_a_hard_linked_file_gets_the_cover_jpg_but_nothing_embedded(album, tmp_path):
    s, w, folder, tracks = album
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    os.link(tracks[1], downloads / "seeding.flac")  # what a torrent client seeds
    w = Worker(dataclasses.replace(s, downloads_dir=downloads), name="w")
    linked = tracks[1].read_bytes()
    apply(w, {"kind": "local", "path": "artwork/front.png"})
    new = (folder / "cover.jpg").read_bytes()
    assert Image.open(folder / "cover.jpg").size == (600, 600)
    assert list((folder / "artwork").glob("*was the cover*"))
    # the file with another name is not written; the other one is
    assert tracks[1].read_bytes() == linked and (downloads / "seeding.flac").read_bytes() == linked
    assert [p.data for p in pictures(tracks[0])] == [new]
    r = rows(w.conn)[7]
    assert r["state"] == "applied" and r["problems"] == {}
    res = json.loads(r["decision"])["result"]
    assert (
        res["embedded"] == 1
        and res["refused"] == []
        and res["not_embedded"] == {"files": 1, "why": "hard-linked", "seeded": 1}
    )
    page = TestClient(create_app(w.settings)).get("/covers?q=7").text
    assert "not embedded: 1 file is a hard link (still seeded)" in page
    # the seeding ended (the downloads copy gone, another link kept): no longer counted as seeded
    (downloads / "seeding.flac").unlink()
    os.link(tracks[1], tmp_path / "media.flac")
    apply(w, {"kind": "local", "path": "artwork/inlay.png"})
    assert json.loads(rows(w.conn)[7]["decision"])["result"]["not_embedded"]["seeded"] == 0


@needs_audio
def test_clear_takes_the_cover_away_and_keeps_it(album):
    s, w, folder, tracks = album
    apply(w, {"kind": "crop", "path": "cover.jpg", "side": "left"})
    assert len(pictures(tracks[0])) == 1
    cropped = (folder / "cover.jpg").read_bytes()
    (folder / "folder.jpg").write_bytes(cropped)  # a cover-named image a music server would take
    apply(w, {"kind": "clear"})
    assert not (folder / "cover.jpg").exists() and not (folder / "folder.jpg").exists()
    assert (folder / "artwork" / "cover (cleared, was the cover).jpg").read_bytes() == cropped
    assert (folder / "artwork" / "folder (cleared, was the cover).jpg").exists()
    assert all(pictures(t) == [] for t in tracks)
    r = rows(w.conn)[7]
    assert r["state"] == "applied" and set(r["problems"]) == {"no-cover"}  # asked for: not odd
    d = json.loads(r["decision"])
    assert d["result"]["cover"] is None and d["result"]["beets_artpath"].startswith("not updated")
    # a cleared or wrong cover is never a choice again; a replaced one is
    (folder / "artwork" / "cover (wrong, was the cover) 2.jpg").write_bytes(cropped)
    (folder / "artwork" / "cover (replaced, was the cover).jpg").write_bytes(cropped)
    shown = [r for r in covers.local_images(str(folder)) if "was the cover" in r]
    assert shown == ["artwork/cover (replaced, was the cover).jpg"]
    assert covers.set_aside("artwork/cover (rip proof, was the cover).PNG") and not covers.set_aside("cover.jpg")
    with pytest.raises(Refused) as e:
        covers.normalise_choice(
            w.conn.execute("SELECT * FROM covers WHERE album_id = 7").fetchone(),
            {"kind": "local", "path": "artwork/cover (cleared, was the cover).jpg"},
        )
    assert e.value.rule == "set-aside"


# --- the API and the image route -----------------------------------------------------------------------


def test_the_image_route_serves_only_the_albums_folder(library, tmp_path):
    s, lib = library
    scan(s)
    client = TestClient(create_app(s))
    outside = tmp_path / "elsewhere"
    img(outside / "private.jpg", 10, 10)
    (lib / "One" / "link.jpg").symlink_to(outside / "private.jpg")
    (lib / "One" / "dir").symlink_to(outside)
    (lib / "One" / "notes.txt").write_text("x")
    base = "/api/v1/covers/1/image/"
    r = client.get(base + "artwork/front.png")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    r = client.get(base + "cover.jpg", params={"size": 100})
    assert r.status_code == 200 and Image.open(io.BytesIO(r.content)).size == (100, 100)
    r = client.get("/api/v1/covers/2/image/cover.jpg", params={"size": 200, "crop": "left"})
    assert Image.open(io.BytesIO(r.content)).size == (200, 200)
    # Two's cover is 1000x500: turned, it stands; a turn is a quarter, a half or three quarters
    r = client.get("/api/v1/covers/2/image/cover.jpg", params={"size": 200, "turn": 90})
    assert Image.open(io.BytesIO(r.content)).size == (100, 200)
    r = client.get("/api/v1/covers/2/image/cover.jpg", params={"turn": 270})
    assert Image.open(io.BytesIO(r.content)).size == (500, 1000)
    assert client.get("/api/v1/covers/2/image/cover.jpg", params={"turn": 45}).json()["rule"] == "bad-turn"
    for path, rule in (("link.jpg", "outside-folder"), ("dir/private.jpg", "outside-folder"),
                       ("%2E%2E/%2E%2E/elsewhere/private.jpg", "outside-folder"),
                       ("Scans%2F..%2F..%2F..%2Felsewhere%2Fprivate.jpg", "outside-folder"),
                       ("notes.txt", "not-an-image"), ("", "outside-folder")):  # fmt: skip
        r = client.get(base + path)
        assert r.status_code in (403, 404) and r.json().get("rule") == rule, (path, r.status_code, r.text)
    page = client.get("/covers")
    assert page.status_code == 200 and "image/cover.jpg" in page.text and "non-square" in page.text
    # a crop button on an image big enough for a square, none on a smaller one
    assert 'data-crop="artwork/front.png"' in page.text and 'data-crop="artwork/disc-edge.jpg"' not in page.text
    assert '<div class="cropper" hidden>' in page.text and "[hidden] { display: none !important; }" in page.text
    assert "data-result" in page.text and "overflow: hidden; }  /* the shade stays on the image */" in page.text
    # an album's images carry its version (the browser keeps them an hour; a new cover.jpg is a new URL),
    # and a card is drawn again in place from the page searched by its album id
    v = client.get("/api/v1/covers/2").json()["version"]
    assert f"image/cover.jpg?size=360&amp;v={v}" in page.text or f"image/cover.jpg?size=360&v={v}" in page.text
    one = client.get("/covers?q=2").text
    assert one.count('class="card"') == 1 and 'data-id="2"' in one and "fetch(`/covers?q=${card.dataset.id}`)" in one


def test_apply_api_versions_tokens_and_choices(library):
    s, _ = library
    w = scan(s)
    client = TestClient(create_app(s))
    write_tok, read_tok = tokens.create(w.conn, "agent", "write"), tokens.create(w.conn, "reader", "read")
    url = "/api/v1/covers/2/apply"
    body = {"kind": "crop", "path": "cover.jpg", "side": "left"}
    assert client.post(url, json=body).json()["rule"] == "if-match-required"
    v = client.get("/api/v1/covers/2").json()["version"]
    r = client.post(url, json=body, headers={"If-Match": str(v + 1)})
    assert (r.status_code, r.json()["rule"], r.json()["version"]) == (409, "version-changed", v)
    r = client.post(url, json=body, headers={"If-Match": str(v), "authorization": f"Bearer {read_tok}"})
    assert r.status_code == 403
    for bad, rule in (({"kind": "url", "url": "file:///etc/passwd"}, "bad-url"),
                      ({"kind": "url", "url": "http://127.0.0.1/x.jpg"}, "url-not-public"),
                      ({"kind": "local", "path": "../One/cover.jpg"}, "outside-folder"),
                      ({"kind": "local", "path": "cover.jpg"}, "is-the-cover"),
                      ({"kind": "crop", "path": "cover.jpg", "box": [0, 0, 50, 50]}, "bad-box"),
                      ({"kind": "local", "path": "cover.jpg", "turn": 45}, "bad-turn"),
                      ({"kind": "caa-release"}, "no-release"), ({"kind": "search"}, "bad-choice")):  # fmt: skip
        r = client.post(url, json=bad, headers={"If-Match": str(v)})
        assert r.json().get("rule") == rule, (bad, r.text)
    r = client.post(url, json=body, headers={"If-Match": str(v)}, params={"dry_run": True})
    assert r.json() == {"dry_run": True, "album_id": 2, "choice": body}
    # a write token may apply: nothing is deleted
    r = client.post(url, json=body, headers={"If-Match": str(v), "authorization": f"Bearer {write_tok}"})
    assert r.status_code == 200
    t = tasks.get(w.conn, r.json()["task"])
    assert t["kind"] == covers.APPLY and t["who"] == "token:agent"
    r = client.post(url, json=body, headers={"If-Match": str(v)})
    assert r.json()["rule"] == "task-open"
    # keep is recorded at once
    v1 = client.get("/api/v1/covers/5").json()["version"]
    r = client.post("/api/v1/covers/5/apply", json={"kind": "keep"}, headers={"If-Match": str(v1)})
    assert r.json() == {"kept": 5, "version": v1 + 1}
    listed = client.get("/api/v1/covers", params={"problem": "no-cover"}).json()
    assert listed["total"] == 1 and listed["covers"][0]["state"] == "kept"
    odd = client.get("/api/v1/covers", params={"state": "odd"}).json()
    assert 5 not in [c["album_id"] for c in odd["covers"]] and 2 in [c["album_id"] for c in odd["covers"]]

    # finding an album: by id, or by words in its artist, title or folder, any case, every state
    def found(q, **kw):
        return [c["album_id"] for c in client.get("/api/v1/covers", params={"q": q, **kw}).json()["covers"]]

    assert found("6") == [6] and found("two") == [2] and sorted(found("one")) == [1, 4] and found("one again") == [4]
    assert found("one", state="kept") == [] and found("nothing like it") == []
    page = client.get("/covers", params={"q": "five"}).text
    assert 'data-id="5"' in page and 'data-id="2"' not in page and "1 found" in page
    # the scan route: one at a time
    assert client.post("/api/v1/covers/scan", json={"caa": False}).status_code == 200
    assert client.post("/api/v1/covers/scan", json={}).json()["rule"] == "task-open"


def test_import_covers_as_decisions(tmp_path):
    s = settings_for(tmp_path)
    conn = db.open_db(s.app_db)
    tsv = tmp_path / "fixed.tsv"
    tsv.write_text("at\talbum_id\talbum\told_cover\tkept_as\tnew_cover\tresult\n"
                   "2001-01-01T10:00:00\t9\tA - B\t/m/A/B/cover.jpg\t/m/A/B/artwork/cover (rip proof).jpg"
                   "\t/m/A/B/cover.jpg\tnew cover, embedded\n"
                   "x\tnot-a-number\t\t\t\t\t\n")  # fmt: skip
    assert covers.import_fixed(conn, str(tsv)) == {"rows": 2, "new": 1, "updated": 0, "skipped": 1}
    assert conn.execute("SELECT COUNT(*) FROM covers").fetchone()[0] == 0
    covers.import_fixed(conn, str(tsv), apply=True, who="cli")
    r = conn.execute("SELECT * FROM covers WHERE album_id = 9").fetchone()
    d = json.loads(r["decision"])
    assert r["state"] == "applied" and r["path"] == "/m/A/B" and d["source"] == "import"
    assert d["result"]["note"] == "new cover, embedded"
    # a second import updates its own rows; a person's later decision stays
    assert covers.import_fixed(conn, str(tsv))["updated"] == 1
    covers.keep(conn, 9, "alice")
    assert covers.import_fixed(conn, str(tsv))["skipped"] == 2


def test_a_pasted_url_is_fetched_without_following_a_redirect(monkeypatch, tmp_path):
    from yamlo import covers as cv
    from yamlo.net import Client

    seen = {}

    class Resp:
        status_code = 302
        content = b""

    def fake_get(url, **kw):
        seen.update(kw)
        return Resp()

    c = Client("test", attempts=1, sleep=lambda s: None)
    monkeypatch.setattr(c.session, "get", fake_get)
    monkeypatch.setattr(cv, "client_for", lambda s: c)
    import pytest

    from yamlo import tasks

    with pytest.raises(tasks.Stopped, match="HTTP 302"):
        cv.fetch(None, "https://example.org/cover.jpg", follow=False)
    assert seen["allow_redirects"] is False


def test_beets_relative_paths_are_read_under_the_library(tmp_path):
    # beets keeps paths under its music directory relative to it: the cover
    # is there, and the rip's own scans are found in the album's folder
    lib = tmp_path / "library"
    one = lib / "Band" / "2001 - One"
    img(one / "cover.jpg", 500, 500)
    img(one / "artwork" / "front.png", 400, 400)
    dummy_items(one)
    albums = [{"id": 1, "album": "One", "art": "Band/2001 - One/cover.jpg", "items": ["Band/2001 - One/01 t.flac"]}]
    s = settings_for(tmp_path, beets_library=beets_lib(tmp_path / "library.db", albums), library_dir=lib)
    a = covers.beets_albums(s.beets_library, base=str(lib))[0]
    assert a["artpath"] == str(one / "cover.jpg") and a["folder"] == str(one)
    w = scan(s)
    r = rows(w.conn)[1]
    assert "no-cover" not in r["problems"]
    assert [c["path"] for c in r["candidates"] if c["kind"] == "local"] == ["artwork/front.png"]


def test_an_album_whose_folder_is_not_there_says_so_and_takes_no_choice(library):
    # beets' rows still point at a folder that was moved away: that is the one
    # problem, no choice applies, and the page offers the rows' removal instead
    s, lib = library
    shutil.rmtree(lib / "Two")
    w = scan(s, caa=False)
    r = rows(w.conn)
    assert list(r[2]["problems"]) == ["no-folder"] and r[2]["state"] == "odd"
    assert r[2]["path"] == str(lib / "Two")
    assert covers.front_of(w.conn.execute("SELECT * FROM covers WHERE album_id = 2").fetchone()) is None
    client = TestClient(create_app(s))
    v = client.get("/api/v1/covers/2").json()["version"]
    res = client.post("/api/v1/covers/2/apply", json={"kind": "clear"}, headers={"If-Match": str(v)})
    assert (res.status_code, res.json()["rule"]) == (409, "no-folder")
    page = client.get("/covers?q=2").text
    assert f'data-forget="{lib / "Two"}"' in page
    # every folder gone at once is a share not mounted: the scan stops, the rows stay as they were
    shutil.rmtree(lib)
    tasks.enqueue(w.conn, covers.SCAN, {}, who="alice")
    assert w.run_once() == "stopped"
    assert rows(w.conn)[1]["problems"].keys() == r[1]["problems"].keys()


# --- the bulk fix ----------------------------------------------------------------------------------


def test_the_bulk_fix_picks_only_a_square_image_named_as_the_front(tmp_path):
    lib = tmp_path / "library"
    a, b, c, d = (lib / n for n in ("A", "B", "C", "D"))
    img(a / "artwork" / "front.jpg", 600, 600)
    img(a / "cd.jpg", 700, 700)  # square, but the disc
    img(a / "folder.jpg", 800, 800)  # a front too, but front comes first
    img(b / "cover.jpg", 1000, 500)  # the current cover, not square
    img(b / "artwork" / "cover (was the cover).jpg", 500, 500)  # an old cover kept: never
    img(b / "Scans" / "F.jpg", 400, 400)
    img(c / "back.jpg", 600, 600)
    img(d / "front.jpg", 200, 200)  # too small
    albums = [
        {"id": 1, "album": "A", "items": dummy_items(a)},
        {"id": 2, "album": "B", "art": b / "cover.jpg", "items": dummy_items(b)},
        {"id": 3, "album": "C", "items": dummy_items(c)},
        {"id": 4, "album": "D", "items": dummy_items(d)},
    ]
    s = settings_for(tmp_path, beets_library=beets_lib(tmp_path / "library.db", albums), library_dir=lib)
    w = scan(s)
    plan = {p["album_id"]: p for p in covers.bulk_plan(w.conn)}
    assert sorted(plan) == [1, 2]
    assert plan[1]["pick"] == {"kind": "local", "path": "artwork/front.jpg", "width": 600, "height": 600}
    assert plan[2]["pick"]["path"] == "Scans/F.jpg" and plan[2]["problems"] == ["non-square"]
    assert plan[1]["current"] == "" and plan[2]["current"] == "cover.jpg"

    client = TestClient(create_app(s))
    assert client.get("/api/v1/covers/bulk").json()["total"] == 2
    page = client.get("/covers/bulk", headers={"x-authentik-username": "alice"}).text
    assert 'data-path="artwork/front.jpg"' in page and 'data-path="Scans/F.jpg"' in page
    items = [{"album_id": p["album_id"], "version": p["version"], "path": p["pick"]["path"]} for p in plan.values()]
    tok = tokens.create(w.conn, "agent", "write")
    r = client.post("/api/v1/covers/bulk", json={"items": items}, headers={"authorization": f"Bearer {tok}"})
    assert (r.status_code, r.json()["rule"]) == (403, "bulk-needs-a-person")
    # a row that changed since the plan is skipped; the other is queued for the person
    items[1]["version"] -= 1
    r = client.post("/api/v1/covers/bulk", json={"items": items}, headers={"x-authentik-username": "alice"})
    j = r.json()
    assert [q["album_id"] for q in j["queued"]] == [1]
    assert j["skipped"] == [{"album_id": 2, "why": "changed since the plan"}]
    t = tasks.get(w.conn, j["queued"][0]["task"])
    assert t["kind"] == covers.APPLY and t["who"] == "alice"
    assert json.loads(t["args"])["choice"] == {"kind": "local", "path": "artwork/front.jpg"}
    # the page follows the applies: queued now, with the album and the task
    ap = client.get("/api/v1/covers/applies").json()
    assert ap["counts"] == {"queued": 1}
    assert ap["items"][0] | {"updated": None} == {"album_id": 1, "task": t["id"], "state": "queued", "who": "alice",
                                                  "note": "", "updated": None}  # fmt: skip
    assert 'id="progress"' in client.get("/covers/bulk", headers={"x-authentik-username": "alice"}).text


def test_thumbnails_are_cached_and_big_decodes_wait_their_turn(tmp_path, monkeypatch):
    from yamlo import covers_web

    monkeypatch.setattr(covers_web.tempfile, "gettempdir", lambda: str(tmp_path / "tmp"))
    p = tmp_path / "scan.png"
    img(p, 800, 600, fmt="PNG")
    first = covers_web.thumb(str(p), 200, None)
    assert Image.open(io.BytesIO(first)).size == (200, 150)
    # the second time comes from the cache: no decode at all
    monkeypatch.setattr("PIL.Image.open", lambda *a, **k: (_ for _ in ()).throw(AssertionError("decoded again")))
    assert covers_web.thumb(str(p), 200, None) == first

    monkeypatch.setattr(covers_web, "PIXEL_BUDGET", 10)
    order, inside = [], threading.Event()

    def big(name):
        with covers_web.decoding(8):
            order.append(f"{name} in")
            inside.set()
            if name == "a":
                threading.Event().wait(0.2)
            order.append(f"{name} out")

    a = threading.Thread(target=big, args=("a",))
    a.start()
    inside.wait(2)
    b = threading.Thread(target=big, args=("b",))
    b.start()
    a.join(2)
    b.join(2)
    assert order == ["a in", "a out", "b in", "b out"]
    # one bigger than the whole budget still runs, alone
    with covers_web.decoding(50):
        pass


def test_a_jpeg_without_its_end_mark_shows_and_can_be_the_cover(tmp_path, monkeypatch):
    from yamlo import covers_web, join, thumbs

    monkeypatch.setattr(covers_web.tempfile, "gettempdir", lambda: str(tmp_path / "tmp"))
    whole = tmp_path / "whole.jpg"
    Image.effect_noise((900, 900), 60).convert("RGB").save(whole, "JPEG", quality=90)
    data = whole.read_bytes()
    assert data.endswith(b"\xff\xd9") and thumbs.mended(data) is data and thumbs.source(str(whole)) == str(whole)
    cut = data[:-2] + b"\xff\x00"
    (tmp_path / "scan.jpg").write_bytes(cut)
    with pytest.raises(OSError):  # Pillow refuses it: when it no longer does, `mended` can go
        Image.open(io.BytesIO(cut)).load()
    # the preview, from the file and from bytes (a cover inside an audio file), and a part of a join
    want = Image.open(io.BytesIO(covers_web.thumb(str(whole), 900, None)))
    for given in (str(tmp_path / "scan.jpg"), cut):
        got = Image.open(io.BytesIO(covers_web.thumb(given, 900, None)))
        assert got.size == (900, 900) and got.getpixel((5, 5)) == want.getpixel((5, 5))
    assert join.load(str(tmp_path / "scan.jpg"), 0.5, "RGB").size == (450, 450)
    # chosen as the cover: the same picture with its end mark, not encoded again
    cover = covers.new_image(None, str(tmp_path), {"kind": "local", "path": "scan.jpg"})
    assert cover == cut + b"\xff\xd9"
    Image.open(io.BytesIO(cover)).load()
    # a download that broke off is still refused, and so is what is no image
    with pytest.raises(tasks.Stopped):
        covers.prepare(data[: len(data) // 2])
    assert thumbs.mended(b"not an image") == b"not an image"
    (tmp_path / "empty.jpg").write_bytes(b"")
    assert thumbs.source(str(tmp_path / "empty.jpg")) == str(tmp_path / "empty.jpg")


def test_a_big_png_renders_in_a_capped_child_and_too_big_says_so(tmp_path, monkeypatch):
    from yamlo import covers_web, thumbs

    monkeypatch.setattr(covers_web.tempfile, "gettempdir", lambda: str(tmp_path / "tmp"))
    p = tmp_path / "big.png"
    img(p, 6000, 5000, fmt="PNG")  # 30 Mpx: about 90 MB decoded
    j = tmp_path / "big.jpg"
    img(j, 4000, 3000)
    assert thumbs.needs_child(str(p), 300) == (True, 30_000_000)
    child, px = thumbs.needs_child(str(j), 300)
    assert not child and px < 4000 * 3000  # a JPEG counts at its draft scale
    seen = []
    real = thumbs.in_child
    monkeypatch.setattr(thumbs, "in_child", lambda *a: seen.append(a) or real(*a))
    out = covers_web.thumb(str(p), 200, "left")
    assert seen and Image.open(io.BytesIO(out)).size[0] <= 200
    # a child out of memory answers 413, and the server lives on
    monkeypatch.setattr(thumbs, "CHILD_BYTES", 120 << 20)
    os.remove(covers_web.thumb_cache(str(p), 200, "left"))
    with pytest.raises(thumbs.TooBig):
        covers_web.thumb(str(p), 200, "left")


# --- a sleeve scanned in two parts, joined -------------------------------------------------------


def sleeve(w=1200, h=1200, seed=1):
    """An image with structure at every scale (smooth blobs and fine noise), as a sleeve's art has."""
    import numpy as np

    rng = np.random.default_rng(seed)
    big = Image.fromarray((rng.random((12, 12, 3)) * 255).astype("uint8")).resize((w, h), Image.Resampling.BICUBIC)
    fine = Image.fromarray((rng.random((h // 8, w // 8, 3)) * 255).astype("uint8")).resize((w, h))
    return Image.blend(big, fine, 0.3)


def test_two_overlapping_parts_are_found_and_joined(tmp_path):
    import numpy as np

    from yamlo import join

    full = sleeve()
    # the top part, and the bottom part scanned 20 px further right: a 200 px overlap
    full.crop((0, 0, 1200, 700)).save(tmp_path / "top.jpg", quality=95)
    full.crop((20, 500, 1200, 1200)).save(tmp_path / "bottom.jpg", quality=95)
    for a, b, first in (("top", "bottom", 0), ("bottom", "top", 1)):  # either order
        p = join.plan(str(tmp_path / f"{a}.jpg"), str(tmp_path / f"{b}.jpg"))
        assert (p["first"], p["axis"]) == (first, "y")
        assert abs(p["at"] - 500) <= 2 and abs(p["shift"] - 20) <= 2 and p["err"] < join.DOUBTFUL
        assert abs(p["size"][0] - 1200) <= 2 and abs(p["size"][1] - 1200) <= 2
    out = join.joined(str(tmp_path / "bottom.jpg"), str(tmp_path / "top.jpg"), p)  # the order the plan was made in
    assert out.size == tuple(p["size"])
    diff = np.abs(
        np.asarray(out.crop((40, 40, 1160, 1160)), float) - np.asarray(full.crop((40, 40, 1160, 1160)), float)
    )
    assert diff.mean() < 8  # the original back, the overlap blended
    # side by side: a gatefold's left and right halves
    full.crop((0, 0, 700, 1200)).save(tmp_path / "left.png")
    full.crop((450, 10, 1200, 1200)).save(tmp_path / "right.png")
    p = join.plan(str(tmp_path / "right.png"), str(tmp_path / "left.png"))
    assert (p["first"], p["axis"]) == (1, "x") and abs(p["at"] - 450) <= 2 and abs(p["shift"] - 10) <= 2
    # two images of different things: laid out somehow, but doubtful
    sleeve(seed=2).crop((0, 0, 1200, 700)).save(tmp_path / "other.jpg", quality=95)
    assert join.plan(str(tmp_path / "top.jpg"), str(tmp_path / "other.jpg"))["err"] > join.DOUBTFUL


@needs_audio
def test_a_join_cuts_the_square_from_the_joined_parts_and_leaves_them_alone(album):
    s, w, folder, tracks = album
    full = sleeve()
    full.crop((0, 0, 1200, 700)).save(folder / "artwork" / "part 1.jpg", quality=95)
    full.crop((0, 450, 1200, 1200)).save(folder / "artwork" / "part 2.jpg", quality=95)
    parts = [folder / "artwork" / "part 1.jpg", folder / "artwork" / "part 2.jpg"]
    before = [(x.read_bytes(), os.stat(x).st_mtime_ns) for x in parts]
    apply(w, {"kind": "join", "paths": ["artwork/part 2.jpg", "artwork/part 1.jpg"], "box": [100, 100, 1100, 1100]})
    assert [(x.read_bytes(), os.stat(x).st_mtime_ns) for x in parts] == before
    cover = Image.open(folder / "cover.jpg")
    assert cover.size == (1000, 1000) and len(pictures(tracks[0])) == 1
    import numpy as np

    want = np.asarray(full.crop((100, 100, 1100, 1100)), float)
    assert np.abs(np.asarray(cover.convert("RGB"), float) - want).mean() < 8
    # a square past the joined image's edge: stopped, nothing changed
    data = (folder / "cover.jpg").read_bytes()
    tid = apply(w, {"kind": "join", "paths": ["artwork/part 1.jpg", "artwork/part 2.jpg"],
                    "box": [400, 400, 1400, 1400]}, outcome="stopped")  # fmt: skip
    assert "outside the image" in tasks.get(w.conn, tid)["note"] and (folder / "cover.jpg").read_bytes() == data
    for choice, rule in (({"kind": "join", "paths": ["artwork/part 1.jpg"], "box": [0, 0, 400, 400]}, "bad-choice"),
                         ({"kind": "join", "paths": ["artwork/part 1.jpg"] * 2, "box": [0, 0, 400, 400]}, "bad-choice"),
                         ({"kind": "join", "paths": ["artwork/part 1.jpg", "artwork/part 2.jpg"]}, "bad-box"),
                         ({"kind": "join", "paths": ["artwork/part 1.jpg", "../x.jpg"], "box": [0, 0, 400, 400]},
                          "outside-folder")):  # fmt: skip
        with pytest.raises(Refused) as e:
            covers.normalise_choice(w.conn.execute("SELECT * FROM covers WHERE album_id = 7").fetchone(), choice)
        assert e.value.rule == rule


def test_the_join_route_previews_the_joined_parts_with_their_full_size(library):
    s, lib = library
    full = sleeve()
    full.crop((0, 0, 1200, 700)).save(lib / "One" / "artwork" / "a.jpg", quality=95)
    full.crop((0, 500, 1200, 1200)).save(lib / "One" / "artwork" / "b.jpg", quality=95)
    scan(s)
    client = TestClient(create_app(s))
    r = client.get("/api/v1/covers/1/join", params={"a": "artwork/a.jpg", "b": "artwork/b.jpg", "size": 600})
    assert r.status_code == 200 and r.headers["x-join-doubtful"] == "0"
    w, h = map(int, r.headers["x-full-size"].split("x"))
    assert abs(w - 1200) <= 2 and abs(h - 1200) <= 2 and max(Image.open(io.BytesIO(r.content)).size) == 600
    assert client.get("/api/v1/covers/1/join", params={"a": "artwork/a.jpg", "b": "artwork/a.jpg"}).status_code == 422
    r = client.get("/api/v1/covers/1/join", params={"a": "artwork/a.jpg", "b": "../../x.jpg"})
    assert r.json()["rule"] == "outside-folder"
    page = client.get("/covers", params={"state": "all"})
    assert 'data-join="artwork/a.jpg"' in page.text


@needs_audio
def test_an_oversize_cover_is_shrunk_and_kept(album, monkeypatch):
    s, w, folder, tracks = album
    import numpy as np

    rng = np.random.default_rng(3)
    big = Image.fromarray((rng.random((12, 12, 3)) * 255).astype("uint8")).resize(
        (1500, 1500), Image.Resampling.BICUBIC
    )
    big.save(folder / "cover.png")
    original = (folder / "cover.png").read_bytes()
    lib = sqlite3.connect(s.beets_library)
    lib.execute("UPDATE albums SET artpath = ? WHERE id = 7", (str(folder / "cover.png").encode(),))
    lib.commit()
    lib.close()
    monkeypatch.setattr(covers, "MAX_BYTES", len(original) - 1)  # this cover: too big for the music server
    tasks.enqueue(w.conn, covers.SCAN, {}, who="alice")
    assert w.run_once() == "done"
    assert "oversize" in rows(w.conn)[7]["problems"]
    plan = {p["album_id"]: p for p in covers.bulk_plan(w.conn)}
    assert plan[7]["pick"] == {"kind": "shrink", "path": "cover.png", "width": 1500, "height": 1500}
    row = w.conn.execute("SELECT * FROM covers WHERE album_id = 7").fetchone()
    apply(w, covers.normalise_choice(row, {"kind": "shrink"}))  # as the page's request is
    new = Image.open(folder / "cover.jpg")
    assert new.format == "JPEG" and new.size == (1500, 1500) and os.path.getsize(folder / "cover.jpg") < len(original)
    assert (folder / "artwork" / "cover (replaced, was the cover).png").read_bytes() == original
    assert len(pictures(tracks[0])) == 1
    d = json.loads(rows(w.conn)[7]["decision"])
    assert d["choice"] == {"kind": "shrink", "path": "cover.png"} and d["outcome"] == "applied"
    assert d["result"]["cover"] == str(folder / "cover.jpg")
    # beets' artpath moves to cover.jpg by `beet modify`, which this setup has no beets for: done by hand here
    lib = sqlite3.connect(s.beets_library)
    lib.execute("UPDATE albums SET artpath = ? WHERE id = 7", (str(folder / "cover.jpg").encode(),))
    lib.commit()
    lib.close()
    covers.rescan_one(w.conn, s, 7)
    assert rows(w.conn)[7]["problems"] == {}  # no longer oversize
    # the new cover fits: nothing to shrink
    with pytest.raises(Refused) as e:
        covers.normalise_choice(
            w.conn.execute("SELECT * FROM covers WHERE album_id = 7").fetchone(), {"kind": "shrink"}
        )
    assert e.value.rule == "fits"


def test_a_shrink_that_still_does_not_fit_changes_nothing(tmp_path, monkeypatch):
    p = tmp_path / "cover.png"
    img(p, 800, 800)
    monkeypatch.setattr(covers, "MAX_BYTES", 10)
    with pytest.raises(tasks.Stopped) as e:
        covers.new_image(None, str(tmp_path), {"kind": "shrink", "path": "cover.png"})
    assert "still" in str(e.value)


# --- looked up elsewhere by the album's ids ----------------------------------------------------------


def jpeg(w, h, color=(30, 30, 200)):
    out = io.BytesIO()
    Image.new("RGB", (w, h), color).save(out, "JPEG")
    return out.getvalue()


class FakeClient:
    """Answers by URL (and query); every request kept, to show none searched by title."""

    discogs_token = "t"

    def __init__(self, answers, images):
        self.answers, self.images, self.asked = answers, images, []
        self.intervals, self.requests, self.cached = {}, 0, 0

    def get_json(self, url, params=None, headers=None):
        self.asked.append((url, dict(params or {})))
        key = url + ("?" + "&".join(f"{k}={v}" for k, v in sorted((params or {}).items())) if params else "")
        return self.answers.get(key, {})

    def get_bytes(self, url, limit=0, follow=True):
        self.asked.append((url, {"follow": follow}))
        return self.images.get(url)


DG = "https://i.discogs.com/abc/front.jpg"
IT = "https://is1-ssl.mzstatic.com/image/thumb/x/y.jpg/3000x3000bb.jpg"


def answers_for(rid=RID):
    return {
        f"https://musicbrainz.org/ws/2/release/{rid}?fmt=json&inc=url-rels": {"relations": []},
        "https://api.discogs.com/database/search?barcode=4988018319559&type=release": {"results": []},
        "https://api.discogs.com/database/search?catno=FLCL-0004&type=release": {
            "results": [
                {"id": 11, "title": "Artist - One", "catno": "FLCL-0004"},
                {"id": 12, "title": "Someone Else - Other", "catno": "FLCL-0004"},  # the same number on another label
                {"id": 13, "title": "Artist - One", "catno": "FLCL-4431"},
            ]
        },
        "https://api.discogs.com/releases/11": {
            "images": [
                {"type": "secondary", "uri": DG, "width": 500, "height": 441},
                {"type": "primary", "uri": "https://evil.example/x.jpg", "width": 1, "height": 1},
            ]
        },
        "https://itunes.apple.com/lookup?entity=album&upc=4988018319559": {
            "results": [
                {"artworkUrl100": IT.replace("3000x3000", "100x100"), "collectionViewUrl": "https://music.apple.com/x"}
            ]
        },
        "https://api.deezer.com/album/upc:4988018319559": {"error": {"code": 800}},
    }


def test_a_lookup_goes_by_the_albums_ids_never_its_title():
    from yamlo import cover_lookup

    a = {
        "mb_albumid": RID,
        "mb_releasegroupid": "",
        "barcode": "4 988018 319559",
        "catalognum": "FLCL-0004",
        "albumartist": "ARTIST",
        "album": "One",
    }
    c = FakeClient(answers_for(), {})
    found, failed = cover_lookup.lookup(c, a)
    assert failed == []
    assert [(f["source"], f["url"], f["via"]) for f in found] == [
        ("discogs", DG, "catalogue number FLCL-0004"),
        ("itunes", IT, "barcode 4988018319559"),
    ]
    assert found[0]["page"] == "https://www.discogs.com/release/11"
    for _url, params in c.asked:
        assert not {"q", "title", "release_title", "artist", "term"} & set(params)
    assert cover_lookup.same_artist("Band* - Band", "BAND") and cover_lookup.same_artist(
        "Various - X", "Various Artists"
    )
    assert not cover_lookup.allowed("http://i.discogs.com/x.jpg") and not cover_lookup.allowed("https://evil.example/x")


def test_the_lookup_task_keeps_what_it_found_and_a_choice_takes_only_that(library, monkeypatch):
    s, lib = library
    shutil.rmtree(lib / "Two")
    img(lib / "Two" / "cover.jpg", 1000, 500)
    dummy_items(lib / "Two")
    conn = sqlite3.connect(s.beets_library)
    conn.execute("UPDATE albums SET barcode = '4988018319559', catalognum = 'FLCL-0004', mb_albumid = ? WHERE id = 2",
                 (RID,))  # fmt: skip
    conn.commit()
    conn.close()
    w = scan(s)
    fake = FakeClient(answers_for(), {DG: jpeg(500, 441), IT: jpeg(1500, 1500)})
    monkeypatch.setattr(covers, "client_for", lambda settings: fake)
    tid = tasks.enqueue(w.conn, covers.LOOKUP, {}, who="alice")
    assert w.run_once() == "done", tasks.get(w.conn, tid)["note"]
    r = rows(w.conn)[2]
    web = [c for c in r["candidates"] if c["kind"] == "web"]
    assert [(c["source"], c["width"], c["height"]) for c in web] == [("discogs", 500, 441), ("itunes", 1500, 1500)]
    assert r["state"] == "odd" and set(r["problems"]) == {"non-square"}
    assert os.path.exists(covers.web_path(s, IT))  # fetched once, kept for the preview and the apply
    # a rescan keeps what was found while the ids stay the same
    w2 = scan(s)
    assert [c["url"] for c in rows(w2.conn)[2]["candidates"] if c["kind"] == "web"] == [DG, IT]
    # a run over all skips an album looked up before; asked for one album, it asks again
    n = len(fake.asked)
    tasks.enqueue(w.conn, covers.LOOKUP, {}, who="alice")
    assert w.run_once() == "done" and len(fake.asked) == n
    # the choice: only an image the lookup found
    row = w.conn.execute("SELECT * FROM covers WHERE album_id = 2").fetchone()
    assert covers.normalise_choice(row, {"kind": "web", "url": IT}) == {"kind": "web", "url": IT, "source": "itunes"}
    with pytest.raises(Refused) as e:
        covers.normalise_choice(row, {"kind": "web", "url": "https://i.discogs.com/other.jpg"})
    assert e.value.rule == "not-found"
    # the page shows them, previews come from the kept copy
    client = TestClient(create_app(s))
    page = client.get("/covers?q=2").text
    assert "look it up elsewhere" in page and "by catalogue number FLCL-0004" in page
    res = client.get("/api/v1/covers/2/web", params={"url": IT, "size": 200})
    assert res.status_code == 200 and Image.open(io.BytesIO(res.content)).size == (200, 200)
    assert client.get("/api/v1/covers/2/web", params={"url": "https://i.discogs.com/x.jpg"}).status_code == 404
    res = client.post("/api/v1/covers/2/lookup", json={})
    assert res.json().get("task"), res.json()


@needs_audio
def test_a_found_image_is_applied_from_its_kept_copy(album, monkeypatch):
    s, w, folder, tracks = album
    fake = FakeClient({}, {IT: jpeg(1500, 1500)})
    monkeypatch.setattr(covers, "client_for", lambda settings: fake)
    row = w.conn.execute("SELECT * FROM covers WHERE album_id = 7").fetchone()
    cands = json.loads(row["candidates"])
    cands[0]["web"] = {"ids": covers.cover_lookup.ids_of(covers.beets_albums(s.beets_library, 7)[0]),
                       "found": [{"source": "itunes", "url": IT, "via": "barcode 1", "page": ""}]}  # fmt: skip
    cands += covers.web_candidates(cands[0])
    w.conn.execute("UPDATE covers SET candidates = ? WHERE album_id = 7", (json.dumps(cands),))
    choice = covers.normalise_choice(w.conn.execute("SELECT * FROM covers WHERE album_id = 7").fetchone(),
                                     {"kind": "web", "url": IT})  # fmt: skip
    apply(w, choice)
    assert Image.open(folder / "cover.jpg").size == (1500, 1500)
    assert len(pictures(tracks[0])) == 1
    assert [u for u, p in fake.asked] == [IT] and fake.asked[0][1] == {"follow": False}


# --- a seeded album's torrent folder -------------------------------------------------------------


def test_a_seeded_albums_torrent_scans_are_choices_and_are_only_read(tmp_path):
    dl = tmp_path / "downloads"
    release = dl / "Band - Discography" / "Albums" / "2004 - One"
    (release / "CD1").mkdir(parents=True)
    (release / "CD1" / "01 a.flac").write_bytes(b"one")  # the release's other disc: another album
    (release / "Bonus CD").mkdir()
    (release / "Bonus CD" / "01 b.flac").write_bytes(b"bonus")
    front = img(release / "Covers" / "front.png", 900, 900, (10, 10, 200))
    img(release / "Covers" / "back.png", 900, 600)
    img(release / "CD1" / "disc.png", 400, 400)  # under another disc's folder: not this album's
    img(dl / "Band - Discography" / "Albums" / "2005 - Two" / "Covers" / "two.png", 500, 500)
    (dl / "Band - Discography" / "Albums" / "2005 - Two" / "01 c.flac").write_bytes(b"two")
    single = dl / "Single"
    single.mkdir()
    (single / "01 d.flac").write_bytes(b"single")
    img(single / "cover.png", 600, 600)
    img(dl / "loose.png", 600, 600)  # the downloads folder itself: never
    lib = tmp_path / "lib"
    (lib / "One Bonus").mkdir(parents=True)
    os.link(release / "Bonus CD" / "01 b.flac", lib / "One Bonus" / "01 b.flac")
    (lib / "Single").mkdir()
    os.link(single / "01 d.flac", lib / "Single" / "01 d.flac")
    (lib / "Mine").mkdir()
    (lib / "Mine" / "01 e.flac").write_bytes(b"mine")
    albums = [{"id": 1, "album": "One Bonus", "items": [lib / "One Bonus" / "01 b.flac"]},
              {"id": 2, "album": "Single", "items": [lib / "Single" / "01 d.flac"]},
              {"id": 3, "album": "Mine", "items": [lib / "Mine" / "01 e.flac"]}]  # fmt: skip
    s = settings_for(tmp_path, beets_library=beets_lib(tmp_path / "library.db", albums), downloads_dir=dl)
    w = scan(s)
    r = rows(w.conn)
    local = {i: [c["path"] for c in r[i]["candidates"] if c["kind"] == "local"] for i in (1, 2, 3)}
    # the release's scans beside the disc's folder, none of another disc's or album's, nor the downloads root's
    assert local[1] == ["@source/Covers/back.png", "@source/Covers/front.png"]
    assert local[2] == ["@source/cover.png"] and local[3] == []
    assert all(c.get("source") for c in r[1]["candidates"] if c["kind"] == "local")
    client = TestClient(create_app(s))
    page = client.get("/covers?q=1").text
    assert "torrent folder: Covers/front.png" in page
    img_url = "/api/v1/covers/1/image/"
    assert client.get(img_url + "%40source/Covers/front.png", params={"size": 200}).status_code == 200
    for path, rule in (("%40source/%2E%2E/%2E%2E/2005 - Two/Covers/two.png", "outside-folder"),
                       ("%40source/%2E%2E/%2E%2E/%2E%2E/%2E%2E/loose.png", "outside-folder"),
                       ("%40source/CD1/01 a.flac", "not-an-image")):  # fmt: skip
        assert client.get(img_url + path).json()["rule"] == rule, path
    assert client.get("/api/v1/covers/3/image/%40source/cover.png").json()["rule"] == "outside-folder"
    # a square cut from the torrent's scan: the scan is read, never changed; the seeded file is not written
    before = (front.read_bytes(), os.stat(front).st_mtime_ns)
    v = client.get("/api/v1/covers/1").json()["version"]
    res = client.post("/api/v1/covers/1/apply", json={"kind": "crop", "path": "@source/Covers/front.png",
                                                      "box": [0, 0, 800, 800]},
                      headers={"If-Match": str(v), "x-authentik-username": "alice"})  # fmt: skip
    assert res.status_code == 200, res.text
    assert w.run_once() == "done"
    assert Image.open(lib / "One Bonus" / "cover.jpg").size == (800, 800)
    assert (front.read_bytes(), os.stat(front).st_mtime_ns) == before
    assert (release / "Bonus CD" / "01 b.flac").read_bytes() == b"bonus"
    d = json.loads(rows(w.conn)[1]["decision"])
    assert d["outcome"] == "applied" and d["result"]["not_embedded"] == {"files": 1, "why": "hard-linked", "seeded": 1}
    # a SOURCE path on an album with no torrent folder is refused
    v3 = client.get("/api/v1/covers/3").json()["version"]
    res = client.post("/api/v1/covers/3/apply", json={"kind": "local", "path": "@source/cover.png"},
                      headers={"If-Match": str(v3), "x-authentik-username": "alice"})  # fmt: skip
    assert res.json()["rule"] == "outside-folder"


# --- a cover only embedded in the files ------------------------------------------------------------


@needs_audio
def test_a_cover_only_embedded_in_the_files_is_offered_and_written_out(tmp_path):
    folder = tmp_path / "lib" / "Embedded"
    folder.mkdir(parents=True)
    tracks = []
    for i in (1, 2):
        p = folder / f"0{i} t.flac"
        fixtures.tone(p, 1.0, 440 * i, fixtures.FLAC)
        tracks.append(p)
    pic = io.BytesIO()
    Image.new("RGB", (500, 500), (20, 120, 220)).save(pic, "JPEG")
    for t in tracks:
        covers.set_picture(str(t), pic.getvalue())
    s = settings_for(tmp_path, beets_library=beets_lib(tmp_path / "library.db",
                                                       [{"id": 9, "album": "Embedded", "items": tracks,
                                                         "art": folder / "cover.jpg"}]))  # fmt: skip
    w = scan(s)
    r = rows(w.conn)[9]
    assert r["state"] == "odd" and "only embedded" in r["problems"]["no-cover"]["detail"]
    e = next(c for c in r["candidates"] if c["kind"] == "embedded")
    assert (e["file"], e["width"], e["height"]) == ("01 t.flac", 500, 500)
    client = TestClient(create_app(s))
    got = client.get("/api/v1/covers/9/embedded", params={"size": 200})
    assert got.status_code == 200 and Image.open(io.BytesIO(got.content)).size == (200, 200)
    assert "embedded in the files" in client.get("/covers?q=9").text
    before = [t.read_bytes() for t in tracks]
    v = client.get("/api/v1/covers/9").json()["version"]
    res = client.post("/api/v1/covers/9/apply", json={"kind": "embedded", "file": "../../elsewhere.flac"},
                      headers={"If-Match": str(v), "x-authentik-username": "alice"})  # fmt: skip
    assert res.status_code == 200, res.text
    assert w.run_once() == "done"
    # the file the scan read, whatever the page sent; written out as it is, the files not touched
    assert (folder / "cover.jpg").read_bytes() == pic.getvalue()
    assert [t.read_bytes() for t in tracks] == before
    r = rows(w.conn)[9]
    assert r["state"] == "applied" and r["problems"] == {}
    d = json.loads(r["decision"])
    assert d["choice"] == {"kind": "embedded", "file": "01 t.flac"} and d["result"]["embedded"] == 0
    assert not client.get("/api/v1/covers/9").json()["current"].get("embedded")


# --- the page follows the library -----------------------------------------------------------------


def test_new_changed_and_removed_albums_follow_any_task(library, tmp_path):
    s, lib = library
    s = dataclasses.replace(s, library_dir=lib)
    w = Worker(s, name="w")
    tasks.kind("nothing", [("one", lambda run: {})])
    # before the first scan nothing is queued: that is a person's to start
    tasks.enqueue(w.conn, "nothing")
    assert w.run_once() == "done" and w.run_once() is None
    scan(s)
    before = {r["album_id"]: r["version"] for r in w.conn.execute("SELECT album_id, version FROM covers")}
    tasks.enqueue(w.conn, "nothing")
    assert w.run_once() == "done" and w.run_once() is None  # the library is as the page has it
    # an import, a re-match (another folder and cover) and a delete
    img(lib / "Seven" / "artwork" / "front.png", 600, 600)
    img(lib / "Two (new)" / "cover.jpg", 640, 640, (9, 9, 9))
    conn = sqlite3.connect(s.beets_library)
    conn.execute("INSERT INTO albums (id, album) VALUES (70, 'Seven')")
    for p in dummy_items(lib / "Seven"):
        conn.execute("INSERT INTO items (album_id, path) VALUES (70, ?)", (os.fsencode(str(p)),))
    conn.execute("UPDATE albums SET artpath = ? WHERE id = 2", (os.fsencode(str(lib / "Two (new)" / "cover.jpg")),))
    conn.execute("DELETE FROM items WHERE album_id IN (2, 6)")
    for p in dummy_items(lib / "Two (new)"):
        conn.execute("INSERT INTO items (album_id, path) VALUES (2, ?)", (os.fsencode(str(p)),))
    conn.execute("DELETE FROM albums WHERE id = 6")
    conn.commit()
    conn.close()
    tid = tasks.enqueue(w.conn, "nothing")
    assert w.run_once() == "done"
    t = w.conn.execute("SELECT kind, who FROM tasks WHERE state = 'queued'").fetchall()
    assert [tuple(x) for x in t] == [(covers.NEW, f"after:{tid}")]
    assert w.run_once() == "done"
    res = json.loads(w.conn.execute("SELECT result FROM task_steps WHERE step = 'new'").fetchone()["result"])
    assert res == {"albums": 2, "odd": 1, "gone": 1}
    r = rows(w.conn)
    assert set(r[70]["problems"]) == {"no-cover"} and r[70]["state"] == "odd"
    assert "artwork/front.png" in [c.get("path") for c in r[70]["candidates"]]
    assert r[2]["problems"] == {} and r[2]["state"] == "ok" and r[6]["state"] == "gone"
    # the others were not looked at again, and nothing more is queued
    after = {x["album_id"]: x["version"] for x in w.conn.execute("SELECT album_id, version FROM covers")}
    assert {i: after[i] for i in (1, 3, 4, 5)} == {i: before[i] for i in (1, 3, 4, 5)}
    assert w.run_once() is None
    tasks.enqueue(w.conn, "nothing")
    assert w.run_once() == "done" and w.run_once() is None
    page = TestClient(create_app(s)).get("/covers", params={"q": "seven"}).text
    assert "Seven" in page and "Nothing here" not in page


def test_a_covers_new_that_failed_is_not_queued_after_every_task(library, monkeypatch):
    s, lib = library
    s = dataclasses.replace(s, library_dir=lib)
    w = scan(s)
    conn = sqlite3.connect(s.beets_library)
    conn.execute("DELETE FROM albums WHERE id = 6")
    conn.commit()
    conn.close()
    monkeypatch.setattr(covers, "drop_gone", lambda *a: 1 / 0)
    # a music share that is not mounted: nothing is queued, no row is lost
    assert covers.queue_new(w.conn, dataclasses.replace(s, library_dir=lib / "away")) is None
    assert covers.queue_new(w.conn, s) and covers.queue_new(w.conn, s) is None  # one at a time
    assert w.run_once() == "failed"
    assert covers.queue_new(w.conn, s) is None
    w.conn.execute("UPDATE tasks SET updated = '2000-01-01T00:00:00+00:00'")
    assert covers.queue_new(w.conn, s)
