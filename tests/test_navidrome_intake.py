"""Navidrome: Subsonic token auth, scans, the native API's missing files and
songs against a fake server, missing files matched with the move logs, the
de-duplicated scan request, the page and its API. The Lidarr intake: the
deferred write waits while a downloads hard link exists and writes once it
is gone, the task end to end, and its schedule seeded from the settings."""

import csv
import hashlib
import json
import os
import struct
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from test_beets import OFFLINE
from test_pipeline import needs_tools, settings_for

from yamlo import db, fixtures, intake, navidrome, tasks
from yamlo.net import Client
from yamlo.pipeline import lock_holder
from yamlo.web import create_app
from yamlo.worker import Worker, ensure_schedules

USER, PASSWORD = "app", "s3cret pass"


class Fake:
    """What the fake Navidrome holds and saw."""

    def __init__(self, missing=None, songs=None, has_missing=True):
        self.missing = missing or []
        self.songs = songs or []
        self.has_missing = has_missing
        self.scans: list[dict] = []
        self.scanning = False
        self.queries: list[dict] = []
        self.logins = 0
        self.jwt = "jwt-1"


def serve(fake: Fake):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send(self, code, body, headers=None):
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):  # noqa: N802
            if self.path != "/auth/login":
                return self.send(404, {})
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if body != {"username": USER, "password": PASSWORD}:
                return self.send(401, {"error": "Invalid username or password"})
            fake.logins += 1
            self.send(200, {"token": fake.jwt, "username": USER})

        def do_GET(self):  # noqa: N802
            u = urlsplit(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            fake.queries.append({"path": u.path, **q})
            if u.path.startswith("/rest/"):
                return self.subsonic(u.path[6:], q)
            if self.headers.get("X-ND-Authorization") != f"Bearer {fake.jwt}":
                return self.send(401, {"error": "Not authenticated"})
            if u.path == "/api/missing" and fake.has_missing:
                rows = fake.missing
            elif u.path == "/api/song":
                rows = [s for s in fake.songs if s["path"].startswith(q.get("path", ""))]
            else:
                return self.send(404, {})
            start, end = int(q.get("_start", 0)), int(q.get("_end", len(rows)))
            self.send(200, rows[start:end], {"X-Total-Count": str(len(rows))})

        def subsonic(self, method, q):
            ok = (q.get("u") == USER and q.get("v") == "1.16.1" and q.get("c") == "yamlo" and q.get("f") == "json"
                  and q.get("t") == hashlib.md5((PASSWORD + q.get("s", "")).encode()).hexdigest())  # fmt: skip
            if not ok:
                return self.send(200, {"subsonic-response": {"status": "failed", "version": "1.16.1",
                                       "error": {"code": 40, "message": "Wrong username or password"}}})  # fmt: skip
            base = {"status": "ok", "version": "1.16.1", "type": "navidrome", "serverVersion": "0.58.0"}
            status = {"scanning": fake.scanning, "count": 120, "folderCount": 12, "lastScan": "2000-01-01T00:00:00Z"}
            if method == "ping":
                return self.send(200, {"subsonic-response": base})
            if method == "startScan":
                if not fake.scanning:  # while it scans, Navidrome answers the same and does nothing
                    fake.scans.append({"full": q.get("fullScan") == "true"})
                status = {**status, "scanning": True, "scanType": "full" if q.get("fullScan") else "quick"}
            elif method != "getScanStatus":
                return self.send(404, {})
            self.send(200, {"subsonic-response": {**base, "scanStatus": status}})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


@pytest.fixture
def fake():
    f = Fake()
    srv, url = serve(f)
    f.url = url
    yield f
    srv.shutdown()


def client(fake, password=PASSWORD) -> navidrome.Navidrome:
    return navidrome.Navidrome(fake.url, USER, password,
                               client=Client("test", intervals={}, attempts=1, sleep=lambda s: None))  # fmt: skip


def nd_settings(tmp_path, fake, **kw):
    return settings_for(tmp_path, navidrome_url=fake.url, navidrome_user=USER, navidrome_password=PASSWORD, **kw)


# --- Subsonic -------------------------------------------------------------------------------


def test_subsonic_token_auth_params():
    nd = navidrome.Navidrome("http://nd.invalid/", USER, PASSWORD)
    p = nd.auth_params("abc123")
    assert p == {"u": USER, "t": hashlib.md5(f"{PASSWORD}abc123".encode()).hexdigest(), "s": "abc123",
                 "v": "1.16.1", "c": "yamlo", "f": "json"}  # fmt: skip
    assert nd.url == "http://nd.invalid"
    assert PASSWORD not in repr(nd)
    assert nd.auth_params()["s"] != nd.auth_params()["s"]  # a new salt each call


def test_the_settings_from_the_environment(monkeypatch, tmp_path):
    from yamlo.settings import load

    monkeypatch.setenv("YAMLO_NAVIDROME_URL", "http://nd.invalid:4533/")
    monkeypatch.setenv("YAMLO_NAVIDROME_USER", USER)
    monkeypatch.setenv("YAMLO_NAVIDROME_PASSWORD", PASSWORD)
    monkeypatch.setenv("YAMLO_INTAKE_DIR", str(tmp_path / "media"))
    s = load()
    assert (s.navidrome_url, s.navidrome_user, s.intake_dir) == ("http://nd.invalid:4533", USER, tmp_path / "media")
    assert PASSWORD not in repr(s) and navidrome.configured(s) and not intake.configured(s)


def test_ping_scan_status_and_a_full_scan(fake):
    nd = client(fake)
    assert nd.ping() == {"api": "1.16.1", "server": "navidrome", "server_version": "0.58.0"}
    st = nd.scan_status()
    assert (st["scanning"], st["count"], st["folders"], st["last_scan"]) == (False, 120, 12, "2000-01-01T00:00:00Z")
    st = nd.start_scan(full=True)
    assert st["scanning"] and st["type"] == "full"
    nd.start_scan()
    assert fake.scans == [{"full": True}, {"full": False}]
    # no password in any request: only its salted token
    assert all(PASSWORD not in json.dumps(q) for q in fake.queries)


def test_a_wrong_password_is_named_by_its_error_code_only(fake):
    with pytest.raises(navidrome.NavidromeError) as e:
        client(fake, password="wrong").ping()
    assert str(e.value) == "subsonic ping: error 40" and e.value.code == 40


def test_navidrome_not_answering_names_the_exception_type():
    nd = navidrome.Navidrome("http://127.0.0.1:9", USER, PASSWORD,
                             client=Client("test", intervals={}, attempts=1, sleep=lambda s: None))  # fmt: skip
    with pytest.raises(navidrome.NavidromeError) as e:
        nd.scan_status()
    assert "ConnectionError" in str(e.value) and PASSWORD not in str(e.value)
    with pytest.raises(navidrome.NavidromeError) as e:
        nd.login()
    assert str(e.value) == "native login: ConnectionError"


# --- the native API ---------------------------------------------------------------------------


def write_moves(path, rows):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, delimiter="\t")
        for src, dst in rows:
            w.writerow(["2000-01-01T00:00:00+00:00", "item_moved", src, dst, "1", ""])


def test_missing_files_paged_and_matched_with_the_move_logs(tmp_path, fake, monkeypatch):
    monkeypatch.setattr(navidrome, "PAGE", 2)
    lib, work = tmp_path / "library", tmp_path / "work"
    new = lib / "Band" / "2001 - Record" / "01 One.flac"
    new.parent.mkdir(parents=True)
    new.write_bytes(b"x")
    fake.missing = [
        {"id": "m1", "path": "Band/Record/01 One.flac", "libraryPath": "/elsewhere", "title": "One"},
        {"id": "m2", "path": "Band/Record/02 Two.flac", "libraryPath": "/elsewhere", "title": "Two"},
        {"id": "m3", "path": "Band/Record/03 Three.flac", "libraryPath": "/elsewhere", "title": "Three"},
    ]
    # One moved twice (renamed, then renamed again); Two moved to a copy that
    # is gone; Three in no log
    write_moves(str(work / "Band" / "beets" / "moves.tsv"),
                [(str(lib / "Band/Record/01 One.flac"), str(lib / "Band/Record (2001)/01 One.flac")),
                 (str(lib / "Band/Record/02 Two.flac"), str(lib / "Band/Gone/02 Two.flac"))])  # fmt: skip
    write_moves(str(work / "_intake" / "beets" / "moves.tsv"),
                [(str(lib / "Band/Record (2001)/01 One.flac"), str(new))])  # fmt: skip
    s = nd_settings(tmp_path, fake)
    rep = navidrome.missing_report(client(fake), s, str(work))
    assert rep["available"] and rep["total"] == 3
    by = {f["id"]: f for f in rep["files"]}
    assert by["m1"]["moved_to"] == str(new) and by["m1"]["exists"] and by["m1"]["hops"] == 2
    assert by["m1"]["path"] == str(lib / "Band/Record/01 One.flac") and by["m1"]["log"] == "_intake"
    assert by["m2"]["state"] == "moved, the new copy is gone" and not by["m2"]["exists"]
    assert by["m3"]["state"] == "not in a move log" and by["m3"]["moved_to"] == ""
    assert rep["counts"] == {"moved": 1, "moved, the new copy is gone": 1, "not in a move log": 1}
    pages = [(q["_start"], q["_end"]) for q in fake.queries if q["path"] == "/api/missing"]
    assert pages == [("0", "2"), ("2", "4")]
    assert fake.logins == 1  # one login for every page
    # without a library dir, Navidrome's own library path is the root
    rows = navidrome.match_missing(fake.missing[:1], {}, None)
    assert rows[0]["path"] == "/elsewhere/Band/Record/01 One.flac"


def test_a_server_without_the_missing_files_api_says_not_available(fake):
    fake.has_missing = False
    m = client(fake).missing()
    assert m == {"available": False, "reason": "this Navidrome has no missing-files API", "total": 0, "files": []}


def test_an_expired_jwt_logs_in_again_once(fake):
    nd = client(fake)
    nd._jwt = "expired"
    assert nd.missing()["available"]
    assert fake.logins == 1
    with pytest.raises(navidrome.NavidromeError) as e:
        client(fake, password="wrong").missing()
    assert str(e.value) == "native login: HTTP 401" and e.value.status == 401


def test_stars_and_plays_on_folders_about_to_move(tmp_path, fake):
    lib = tmp_path / "library"
    fake.songs = [
        {"path": "Band/2001 - Record/01 One.flac", "title": "One", "starred": True, "playCount": 3},
        {"path": "Band/2001 - Record/02 Two.flac", "title": "Two", "rating": 4},
        {"path": "Band/2001 - Record/03 Three.flac", "title": "Three"},
        {"path": "Band/2001 - Record 2/01 X.flac", "title": "X", "starred": True},
    ]
    out = navidrome.annotations(client(fake), [str(lib / "Band" / "2001 - Record"), "/outside"], str(lib))
    assert out[0]["songs"] == 3 and (out[0]["starred"], out[0]["rated"], out[0]["plays"]) == (1, 1, 3)
    assert [t["title"] for t in out[0]["tracks"]] == ["One", "Two"]
    assert out[1]["error"] == "not under the library"
    # the planned deletes' folders under the library
    conn = db.open_db(tmp_path / "app.db")
    plan = {"rows": [{"path": str(lib / "Band" / "2001 - Record")}], "files": [{"path": "/outside/a.flac"}]}
    conn.execute("INSERT INTO deletes (kind, target, plan, planned_at) VALUES ('library-remove', 't', ?, ?)",
                 (json.dumps(plan), db.now()))  # fmt: skip
    assert navidrome.planned_folders(conn, str(lib)) == [str(lib / "Band" / "2001 - Record")]


# --- the scan request ---------------------------------------------------------------------------


def test_a_scan_request_is_de_duplicated(tmp_path, fake):
    s = nd_settings(tmp_path, fake)
    w = Worker(s, name="w")
    a = navidrome.request_scan(w.conn, s, who="task:1")
    assert navidrome.request_scan(w.conn, s) == a
    assert json.loads(tasks.get(w.conn, a)["args"]) == {}
    assert navidrome.request_scan(w.conn, s, full=True) == a  # the queued one becomes a full scan
    assert json.loads(tasks.get(w.conn, a)["args"]) == {"full": True}
    assert w.run_once() == "done"
    res = json.loads(w.conn.execute("SELECT result FROM task_steps WHERE task_id = ?", (a,)).fetchone()["result"])
    assert res["scanning"] and fake.scans == [{"full": True}]
    assert navidrome.request_scan(w.conn, s) != a  # the last one ran: a new one
    # Navidrome not configured: nothing queued; a scan task alone is skipped
    bare = settings_for(tmp_path)
    assert navidrome.request_scan(w.conn, bare) is None
    w2 = Worker(bare, name="w2")
    w2.conn.execute("DELETE FROM tasks WHERE state = 'queued'")
    tid = tasks.enqueue(w2.conn, navidrome.SCAN_KIND)
    assert w2.run_once() == "done"
    assert "skipped" in w2.conn.execute("SELECT result FROM task_steps WHERE task_id = ?", (tid,)).fetchone()[0]


def test_a_request_while_navidrome_scans_is_kept_until_it_is_over(tmp_path, fake, monkeypatch):
    from yamlo import worker

    monkeypatch.setattr(worker, "SCAN_LOOK_SECONDS", 0)
    s = nd_settings(tmp_path, fake)
    w, web = Worker(s, name="w"), TestClient(create_app(s))
    fake.scanning = True
    t = navidrome.request_scan(w.conn, s, who="task:1")
    assert w.run_once() == "done"
    res = json.loads(w.conn.execute("SELECT result FROM task_steps WHERE task_id = ?", (t,)).fetchone()["result"])
    assert res["waits"] and fake.scans == []
    # the button's too, and a full one is not made a quick one by the next
    for full in (True, False):
        assert web.post("/api/v1/navidrome/scan", json={"full": full}).json()["scan"]["waits"]
    assert "a full scan starts after it" in web.get("/navidrome").text
    assert w.run_once() is None and fake.scans == []
    fake.scanning = False
    assert w.run_once() == "done" and fake.scans == [{"full": True}]
    assert w.run_once() is None and fake.scans == [{"full": True}]  # once
    assert "scan starts after it" not in web.get("/navidrome").text
    # Navidrome away: the worker goes on, the request stays
    tasks.set_setting(w.conn, navidrome.WAITING, "quick")
    monkeypatch.setattr(navidrome.Navidrome, "scan_status", lambda self: (_ for _ in ()).throw(
        navidrome.NavidromeError("away")))  # fmt: skip
    assert w.run_once() is None and tasks.setting(w.conn, navidrome.WAITING) == "quick"


def test_the_page_and_its_api(tmp_path, fake):
    work = tmp_path / "work"
    fake.missing = [{"id": "m1", "path": "A/B/01 a.flac", "title": "a", "album": "B"}]
    write_moves(str(work / "A" / "beets" / "moves.tsv"),
                [(str(tmp_path / "library" / "A/B/01 a.flac"), str(tmp_path / "nowhere.flac"))])  # fmt: skip
    app = TestClient(create_app(nd_settings(tmp_path, fake)))
    r = app.get("/api/v1/navidrome/scan")
    assert r.status_code == 200 and r.json()["scan"]["count"] == 120
    r = app.post("/api/v1/navidrome/scan", json={"full": True}, headers={"x-authentik-username": "alice"})
    assert r.status_code == 200 and r.json()["full"] and fake.scans == [{"full": True}]
    m = app.get("/api/v1/navidrome/missing").json()
    assert m["files"][0]["moved_to"] == str(tmp_path / "nowhere.flac") and not m["files"][0]["exists"]
    page = app.get("/navidrome")
    assert page.status_code == 200 and "01 a.flac" in page.text and "idle" in page.text
    assert app.get("/api/v1/navidrome/annotations").json() == []
    assert 'href="/navidrome"' in app.get("/").text
    # not configured: said, not an error page
    bare = TestClient(create_app(settings_for(tmp_path / "bare")))
    assert bare.get("/api/v1/navidrome/scan").json()["rule"] == "navidrome-not-configured"
    assert "Not configured" in bare.get("/navidrome").text
    # Navidrome refusing the app user: a 502 naming the error code
    wrong = TestClient(create_app(settings_for(tmp_path / "w", navidrome_url=fake.url, navidrome_user=USER,
                                               navidrome_password="wrong")))  # fmt: skip
    r = wrong.post("/api/v1/navidrome/scan", json={})
    assert r.status_code == 502 and r.json()["detail"] == "subsonic getScanStatus: error 40"


# --- the intake ---------------------------------------------------------------------------------


def tiny_flac(path) -> None:
    """A FLAC with a STREAMINFO block and no audio: enough for a tag write."""
    info = struct.pack(">HH", 4096, 4096) + b"\0" * 6
    info += ((44100 << 44) | (1 << 41) | (15 << 36)).to_bytes(8, "big") + b"\0" * 16
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(b"fLaC" + bytes([0x80, 0, 0, 34]) + info)


def tag(path, name):
    from mutagen.flac import FLAC

    return (FLAC(path).get(name) or [None])[0]


def test_the_deferred_write_waits_while_a_downloads_link_exists(tmp_path):
    from beets import config
    from beets.library import Item, Library

    downloads, media, lib = tmp_path / "downloads", tmp_path / "media", tmp_path / "library"
    seeded = downloads / "Torrent" / "01.flac"
    tiny_flac(seeded)
    os.makedirs(media / "Band", exist_ok=True)
    os.link(seeded, media / "Band" / "01 One.flac")
    os.makedirs(lib / "Band", exist_ok=True)
    os.link(media / "Band" / "01 One.flac", lib / "Band" / "01 One.flac")
    # a second album, its torrent gone already: Lidarr's file and the library's
    other = media / "Band" / "02 Two.flac"
    tiny_flac(other)
    os.link(other, lib / "Band" / "02 Two.flac")
    config.clear()
    config.read(user=False, defaults=True)
    library = Library(str(tmp_path / "library.db"), str(lib))
    for name, title in (("01 One.flac", "One"), ("02 Two.flac", "Two")):
        library.add(Item(path=str(lib / "Band" / name), title=title, artist="Band", intake="lidarr"))
    library.add(Item(path=str(tmp_path / "elsewhere.flac"), title="Not intake"))

    res = intake.write_deferred(library, str(downloads), dry_run=True)
    assert (res["todo"], res["written"], res["waiting"], res["dry_run"]) == (2, 1, 1, True)
    assert tag(lib / "Band" / "02 Two.flac", "title") is None  # a dry run writes nothing

    res = intake.write_deferred(library, str(downloads))
    assert (res["seeded"], res["todo"], res["written"], res["waiting"], res["failed"]) == (1, 2, 1, 1, 0)
    assert tag(lib / "Band" / "02 Two.flac", "title") == "Two"
    assert tag(lib / "Band" / "01 One.flac", "title") is None and tag(seeded, "title") is None  # still seeded

    os.unlink(seeded)  # the torrent is gone
    res = intake.write_deferred(library, str(downloads))
    assert (res["todo"], res["written"], res["waiting"]) == (1, 1, 0)
    assert tag(lib / "Band" / "01 One.flac", "title") == "One"
    assert tag(media / "Band" / "01 One.flac", "title") == "One"  # the same file
    assert all(i.get("intake_written") for i in library.items("intake:lidarr"))
    assert intake.write_deferred(library, str(downloads))["todo"] == 0


def test_the_intake_schedule_is_seeded_off_without_its_settings(tmp_path):
    w = Worker(settings_for(tmp_path, inbox_dir=None), name="w")
    ensure_schedules(w.conn, w.settings)
    row = w.conn.execute("SELECT * FROM schedules WHERE name = 'intake'").fetchone()
    assert (row["task_kind"], row["every_minutes"], row["enabled"]) == ("intake", 360, 0)
    assert w.due() == []
    on = settings_for(tmp_path, inbox_dir=None, intake_dir=tmp_path / "media", downloads_dir=tmp_path / "downloads")
    w.conn.execute("UPDATE schedules SET every_minutes = 60 WHERE name = 'intake'")
    ensure_schedules(w.conn, on)
    row = w.conn.execute("SELECT * FROM schedules WHERE name = 'intake'").fetchone()
    assert (row["enabled"], row["every_minutes"]) == (1, 60)  # the interval stays as set
    w.settings = on
    queued = w.due()
    assert len(queued) == 1 and tasks.get(w.conn, queued[0])["kind"] == "intake"
    assert tasks.get(w.conn, queued[0])["who"] == "schedule:intake"
    assert w.due() == []  # one at a time
    ensure_schedules(w.conn, settings_for(tmp_path, inbox_dir=None))  # the settings gone: off again
    assert w.conn.execute("SELECT enabled FROM schedules WHERE name = 'intake'").fetchone()[0] == 0


def test_the_intake_without_its_settings_stops(tmp_path):
    w = Worker(settings_for(tmp_path), name="w")
    tid = tasks.enqueue(w.conn, "intake")
    assert w.run_once() == "stopped"
    assert "YAMLO_INTAKE_DIR" in tasks.get(w.conn, tid)["note"]


@needs_tools
def test_the_intake_links_now_and_writes_once_the_torrent_is_gone(tmp_path):
    downloads, media, lib, work = tmp_path / "downloads", tmp_path / "media", tmp_path / "library", tmp_path / "work"
    src = downloads / "Fixture Artist - Album"
    files = fixtures._tracks(src, "flac", fixtures.FLAC, tags=False)
    album = media / "Fixture Artist" / "Album"
    album.mkdir(parents=True)
    for f in files:
        os.link(f, album / os.path.basename(f))
    s = settings_for(tmp_path, intake_dir=media, downloads_dir=downloads)
    w = Worker(s, name="w")
    tid = tasks.enqueue(w.conn, "intake", {"plugins": OFFLINE})
    assert w.run_once() == "done", tasks.get(w.conn, tid)["note"]
    steps = {r["step"]: json.loads(r["result"]) for r in
             w.conn.execute("SELECT step, result FROM task_steps WHERE task_id = ?", (tid,))}  # fmt: skip
    assert steps["import"]["linked"] == len(files)
    assert (steps["write"]["written"], steps["write"]["waiting"]) == (0, len(files))
    linked = [os.path.join(dp, f) for dp, _, fs in os.walk(lib) for f in fs if f.endswith(".flac")]
    assert len(linked) == len(files) and all(os.stat(p).st_nlink == 3 for p in linked)
    assert os.path.exists(work / "_intake" / "beets" / "moves.tsv") and lock_holder(str(work)) == ""
    before = {p: os.stat(p).st_mtime_ns for p in linked}
    for f in files:
        os.unlink(f)
    tid = tasks.enqueue(w.conn, "intake", {"plugins": OFFLINE})
    assert w.run_once() == "done"
    res = json.loads(w.conn.execute("SELECT result FROM task_steps WHERE task_id = ? AND step = 'write'",
                                    (tid,)).fetchone()[0])  # fmt: skip
    assert (res["written"], res["waiting"], res["failed"]) == (len(files), 0, 0)
    assert all(os.stat(p).st_mtime_ns != before[p] for p in linked)


def test_missing_files_in_a_quarantined_folder_a_rematch_log_or_renumbered(tmp_path, fake):
    lib, work = tmp_path / "library", tmp_path / "work"
    album = lib / "Band" / "2001 - Record [7]"
    q = tmp_path / "_doubles" / "Band" / "2001 - Record [7]"
    q.mkdir(parents=True)
    (q / "01-01 One.flac").write_bytes(b"x")
    box = lib / "Band" / "1990 - Box"
    box.mkdir(parents=True)
    (box / "01-03 Song.flac").write_bytes(b"x")
    redone = lib / "Band" / "1999 - Redone" / "01 Two.flac"
    redone.parent.mkdir(parents=True)
    redone.write_bytes(b"x")
    (work / "doubles").mkdir(parents=True)
    with open(work / "doubles" / "quarantined.tsv", "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, delimiter="\t")
        w.writerow(["at", "kind", "from", "to", "mbid", "album_id", "kept_album", "kept_dir", "why"])
        w.writerow(["2000-01-02T00:00:00+00:00", "album", str(album), str(q), "m", "7", "3", "/k", "your pick"])
    write_moves(str(work / "rematch" / "12" / "moves.tsv"),
                [(str(lib / "Band/1999 - Old/01 Two.flac"), str(redone))])  # fmt: skip
    fake.missing = [
        {"id": "q1", "path": "Band/2001 - Record [7]/01-01 One.flac", "title": "One"},
        {"id": "q2", "path": "Band/2001 - Record [7]/01-02 Gone.flac", "title": "Gone"},
        {"id": "r1", "path": "Band/1999 - Old/01 Two.flac", "title": "Two"},
        {"id": "n1", "path": "Band/1990 - Box/04-41 Song.flac", "title": "Song"},
        {"id": "x1", "path": "Band/1990 - Box/04-42 Other.flac", "title": "Other"},
    ]
    s = nd_settings(tmp_path, fake)
    rep = navidrome.missing_report(client(fake), s, str(work))
    by = {f["id"]: f for f in rep["files"]}
    assert (by["q1"]["state"], by["q1"]["moved_to"]) == ("quarantined", str(q / "01-01 One.flac"))
    assert by["q1"]["log"] == "doubles quarantine"
    assert by["q2"]["state"] == "quarantined, then deleted"
    assert (by["r1"]["state"], by["r1"]["log"]) == ("moved", "rematch 12")
    assert (by["n1"]["state"], by["n1"]["moved_to"]) == ("re-imported under a new number", str(box / "01-03 Song.flac"))
    assert by["x1"]["state"] == "not in a move log"
