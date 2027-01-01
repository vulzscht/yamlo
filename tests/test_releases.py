"""New releases: what of ListenBrainz's list is kept for the library's
artists, what the page leaves out, and getting one through a fake Prowlarr
and a fake qBittorrent, with no key reaching the page."""

import json
import sqlite3
import threading
from dataclasses import replace
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote_to_bytes, urlsplit

import pytest
from fastapi.testclient import TestClient
from test_pipeline import settings_for

from yamlo import db, releases, tasks, torrents
from yamlo.net import NetError
from yamlo.review import Refused
from yamlo.web import create_app
from yamlo.worker import Worker, ensure_schedules

KEY, PASSKEY = "prowlarr-key", "tracker-passkey"
VARIOUS = "89ad4ac3-39f7-470e-963a-56509c546377"
TODAY = date(2001, 6, 15)


def mbid(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


ONE, TWO, STRANGER = mbid(1), mbid(2), mbid(3)


def library(path, albums):
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE albums (id INTEGER PRIMARY KEY, albumartist TEXT, album TEXT, year INTEGER,"
              " mb_albumartistid TEXT, mb_releasegroupid TEXT)")  # fmt: skip
    c.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, album_id INTEGER, title TEXT, path BLOB)")
    c.executemany("INSERT INTO albums (albumartist, album, year, mb_albumartistid, mb_releasegroupid)"
                  " VALUES (?, ?, ?, ?, ?)", albums)  # fmt: skip
    c.commit()
    c.close()
    return path


ALBUMS = [
    ("One & Two", "Together", 1999, f"{ONE}; {TWO}", mbid(100)),
    ("One", "First", 1990, ONE, mbid(101)),
    ("Two", "Here Already", 2001, TWO, ""),
    ("Various Artists", "A Mix", 1999, VARIOUS, mbid(102)),
    ("No Id", "Something", 1999, "", ""),
    ("Two with Guests", "Party", 1998, TWO, ""),
]


def entry(n, title, day, artists=(ONE,), first="Album", second=None, credit="One"):
    return {"release_group_mbid": mbid(n), "release_mbid": mbid(n + 5000), "release_name": title,
            "release_date": day, "artist_mbids": list(artists), "artist_credit_name": credit,
            "release_group_primary_type": first, "release_group_secondary_type": second}  # fmt: skip


@pytest.fixture
def site(tmp_path):
    s = settings_for(tmp_path, beets_library=library(tmp_path / "library.db", ALBUMS), downloads_dir=tmp_path / "down")
    c = db.open_db(s.app_db)
    yield s, c
    c.close()


def put(c, s, *rows, run=1, today=TODAY):
    return releases.keep(c, list(rows), releases.Shelf(s).artists, run, today)


def test_the_list_is_cut_to_the_library_s_artists(site):
    s, c = site
    shelf = releases.Shelf(s)
    assert shelf.artists == {ONE: "One", TWO: "Two"}  # nobody in particular is no artist
    done = put(c, s, entry(1, "New", "2001-06-01"), entry(1, "New", "2001-05-01"),
               entry(2, "Theirs", "2001-06-01", [STRANGER]), entry(3, "Sampler", "2001-06-01", [VARIOUS]),
               entry(4, "Later", "2001-07-01", [STRANGER, TWO]), entry(5, "No day", ""),
               {"release_name": "broken"})  # fmt: skip
    assert done == {"listed": 7, "kept": 2, "new": 2, "gone": 0}
    d = releases.listing(c, s, TODAY)
    # an album with two releases is there once, from its first day
    assert [(x["title"], x["date"]) for x in d["out"]] == [("New", "2001-05-01")]
    assert [(x["title"], x["library_artist"]) for x in d["coming"]] == [("Later", "Two")]


def test_what_the_library_has_is_left_out(site):
    s, c = site
    put(c, s, entry(101, "First", "2001-06-01"), entry(6, "Here already!", "2001-06-01", [TWO]),
        entry(7, "First", "2001-06-01"))  # fmt: skip
    d = releases.listing(c, s, TODAY)
    # by its group; by its name and year; but an old album's name is no reason
    assert d["in_library"] == 2 and [x["group"] for x in d["out"]] == [mbid(7)]


def test_what_left_the_list_goes_unless_a_person_touched_it(site):
    s, c = site
    put(c, s, *[entry(n, f"Album {n}", "2001-06-01") for n in (1, 2, 3)], entry(4, "Long ago", "2001-01-01"))
    c.execute("UPDATE new_releases SET state = 'hidden' WHERE group_id = ?", (mbid(2),))
    done = put(c, s, entry(1, "Album 1, renamed", "2001-08-01"), run=2)
    assert (done["new"], done["gone"]) == (0, 1)
    d = releases.listing(c, s, TODAY)
    assert [x["title"] for x in d["coming"]] == ["Album 1, renamed"]
    assert [x["title"] for x in d["hidden"]] == ["Album 2"]
    assert [x["title"] for x in d["out"]] == ["Long ago"]  # only older than the list reaches
    assert releases.listing(c, s, TODAY + timedelta(days=500))["out"] == [] != d["out"]


def test_an_artist_can_be_left_out(site):
    s, c = site
    put(c, s, entry(1, "Alone", "2001-06-01"), entry(2, "Both", "2001-06-02", [ONE, TWO]))
    releases.follow(c, ONE, "One", False)
    d = releases.listing(c, s, TODAY)
    assert [(x["title"], x["library_artist"]) for x in d["out"]] == [("Both", "Two")]
    put(c, s, entry(3, "Solo", "2001-06-03", [TWO], credit="2"))
    x = releases.listing(c, s, TODAY)["out"][0]
    assert (x["name"], x["library_artist"], x["query"]) == ("2", "Two", "2 Solo")  # alone: as it is credited
    assert d["not_followed"] == [{"id": ONE, "name": "One"}]
    releases.follow(c, ONE, "One", True)
    assert len(releases.listing(c, s, TODAY)["out"]) == 3
    put(c, s, entry(4, "Joint", "2001-06-04", [TWO, STRANGER], credit="Zwei, Three & Four"))
    x = releases.listing(c, s, TODAY)["out"][0]
    assert (x["name"], x["query"]) == ("Two", "Zwei Joint")  # the first of those it is credited to


@pytest.mark.parametrize(
    ("first", "second", "kind"),
    [("Album", None, "album"), ("EP", None, "ep"), ("Album", "Soundtrack", "soundtrack"), ("Single", "Live", "single"),
     ("Album", "DJ-mix", "remix"), ("Album", "Live", "live"), ("Broadcast", None, "other"), (None, None, "other")],
)  # fmt: skip
def test_kinds(first, second, kind):
    assert releases.kind_of(first, second) == kind


def test_the_search_s_words():
    assert releases.query_for("One", "Film: Part Two: Original Motion Picture Soundtrack") == "One Film Part Two"
    assert releases.query_for("One", "Original Soundtrack") == "One Original Soundtrack"  # nothing else to ask for
    assert releases.query_for("KIN", "Kin: The Film (songs)") == "Kin The Film"  # the name once
    assert releases.query_for("Kin", "Kindred") == "Kin Kindred"
    assert releases.query_for("AC/DC", "Don't Stop (deluxe) [2001]") == "AC DC Don't Stop"


def test_the_task_reads_the_list_and_says_what_went_wrong(site, monkeypatch):
    s, c = site
    w = Worker(s, name="w")
    ensure_schedules(w.conn, s)
    row = w.conn.execute("SELECT * FROM schedules WHERE name = 'releases'").fetchone()
    assert (row["task_kind"], row["every_minutes"], row["enabled"]) == (releases.KIND, 1440, 1)
    w.conn.execute("UPDATE schedules SET enabled = 0")
    monkeypatch.setattr(releases, "fetch", lambda settings: [entry(1, "New", date.today().isoformat())])
    t = tasks.enqueue(w.conn, releases.KIND)
    assert w.run_once() == "done"
    step = json.loads(w.conn.execute("SELECT result FROM task_steps WHERE task_id = ?", (t,)).fetchone()["result"])
    assert step == {"artists": 2, "listed": 1, "kept": 1, "new": 1, "gone": 0}

    bare = replace(s, beets_library=library(s.data_dir / "bare.db", ALBUMS[3:5]))
    assert releases.step_check(tasks.Run(w.conn, {"id": 0}, {}, bare)) == {"artists": 0}  # nobody: nothing is asked

    def down(settings):
        raise NetError("the host: HTTP 503")

    monkeypatch.setattr(releases, "fetch", down)
    t = tasks.enqueue(w.conn, releases.KIND)
    assert w.run_once() == "stopped"
    page = TestClient(create_app(s)).get("/releases").text
    assert "the last check: no list: the host: HTTP 503" in page and "<b>One</b> · New" in page
    w.conn.close()


def test_an_empty_answer_changes_nothing(site):
    class Empty:
        def get_json(self, url, params=None):
            return {"payload": {"releases": []}}

    with pytest.raises(tasks.Stopped):
        releases.fetch(site[0], Empty())


# ---- Prowlarr and qBittorrent


def torrent(name: str) -> bytes:
    info = b"d6:lengthi5e4:name%d:%s12:piece lengthi16384e6:pieces20:%se" % (len(name), name.encode(), b"x" * 20)
    url = f"http://tracker.example/{PASSKEY}".encode()
    return b"d8:announce%d:%s4:info%se" % (len(url), url, info)


MAGNET_HASH = "ab" * 20


class Fake:
    """Both servers in one: what they hold, and what they were asked."""

    def __init__(self):
        self.have: dict[str, dict] = {}
        self.asked: list[tuple[str, dict]] = []
        self.adds: list[bytes] = []
        self.login = ""  # a password it wants
        self.status = 200
        self.ignores = False  # an add that does nothing
        self.base = ""

    def results(self):
        # Prowlarr names itself as it was asked, or as its own settings say
        link = f"http://prowlarr.example/1/download?apikey={KEY}&link=secret&file=A"
        row = {"protocol": "torrent", "indexer": "Tracker", "size": 5, "publishDate": "2001-06-01T00:00:00Z"}
        return [
            {**row, "title": "few seeds", "seeders": 1, "downloadUrl": link, "infoUrl": "http://tracker.example/t/1"},
            {**row, "title": "magnet", "seeders": 7, "magnetUrl": link.replace("/1/", "/2/"), "infoUrl": "data:x"},
            {**row, "title": "away", "seeders": 3, "downloadUrl": link.replace("/1/", "/3/")},
            {**row, "title": "login page", "seeders": 2, "downloadUrl": link.replace("/1/", "/4/")},
            {**row, "title": "usenet", "protocol": "usenet", "downloadUrl": link},
            {**row, "title": "no link"},
        ]  # fmt: skip


@pytest.fixture
def fake():
    f = Fake()

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send(self, code, body=b"", **headers):
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            for k, v in headers.items():
                self.send_header(k.replace("_", "-"), v)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802
            u = urlsplit(self.path)
            q = parse_qs(u.query)
            f.asked.append((u.path, q))
            if u.path == "/api/v1/search":
                ok = self.headers.get("X-Api-Key") == KEY
                return self.send(f.status if ok else 401, json.dumps(f.results()).encode())
            if u.path == "/1/download":
                return self.send(200, torrent("An Album"))
            if u.path == "/2/download":
                return self.send(301, Location=f"magnet:?xt=urn:btih:{MAGNET_HASH}&dn=B")
            if u.path == "/3/download":
                return self.send(301, Location=f"http://tracker.example/dl?key={PASSKEY}")
            if u.path == "/4/download":
                return self.send(200, b"<html>sign in</html>")
            if u.path == "/api/v2/torrents/info":
                if f.login and "SID=ok" not in (self.headers.get("Cookie") or ""):
                    return self.send(403)
                hashes = q["hashes"][0].split("|")
                return self.send(200, json.dumps([t for h, t in f.have.items() if h in hashes]).encode())
            self.send(404)

        def do_POST(self):  # noqa: N802
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path == "/api/v2/auth/login":
                if parse_qs(body.decode())["password"] == [f.login]:
                    return self.send(200, b"Ok.", Set_Cookie="SID=ok; path=/")
                return self.send(200, b"Fails.")
            body = body if b"form-data" in body else unquote_to_bytes(body)
            f.adds.append(body)
            h = MAGNET_HASH if b"magnet:" in body else torrents.infohash(torrent("An Album"))
            if not f.ignores:
                f.have[h] = {"hash": h, "name": "An Album", "progress": 0.25, "state": "stalledDL",
                             "save_path": "/data", "content_path": "/data/An Album",
                             "magnet_uri": PASSKEY, "tracker": PASSKEY}  # fmt: skip
            self.send(200, b"Ok.")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    f.base = f"http://127.0.0.1:{srv.server_port}"
    yield f
    srv.shutdown()


@pytest.fixture
def shop(site, fake, monkeypatch):
    """(client, settings, connection) with one new release in the list."""
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")  # never asked: both are neighbours
    s, c = site
    s = replace(s, prowlarr_url=fake.base, prowlarr_api_key=KEY, prowlarr_indexers=(1, 5), qbittorrent_url=fake.base,
                qbittorrent_category="music")  # fmt: skip
    put(c, s, entry(1, "New", "2001-06-01"), today=date.today())
    c.execute("UPDATE new_releases SET date = ?", (date.today().isoformat(),))
    return TestClient(create_app(s)), s, c


AT = f"/api/v1/releases/{mbid(1)}"


def find(client, title):
    r = client.get(f"{AT}/search", params={"query": "one new"})
    assert r.status_code == 200, r.text
    return next(x["id"] for x in r.json()["results"] if x["title"] == title)


def test_a_search_gives_torrents_and_keeps_the_keys(shop, fake):
    client, s, _ = shop
    r = client.get(f"{AT}/search")
    assert r.json()["query"] == "One New"
    assert [x["title"] for x in r.json()["results"]] == ["magnet", "away", "login page", "few seeds"]
    assert [x["page"] for x in r.json()["results"]] == ["", "", "", "http://tracker.example/t/1"]
    assert KEY not in r.text and "download?" not in r.text
    _, asked = fake.asked[0]
    assert asked["categories"] == ["3000"] and asked["indexerIds"] == ["1", "5"] and "apikey" not in asked
    page = client.get("/releases").text
    assert KEY not in page and 'value="One New"' in page and "CAN_SEND = true" in page
    assert KEY not in repr(s)
    fake.status = 500
    bad = client.get(f"{AT}/search")
    assert bad.status_code == 502 and bad.json()["detail"] == "Prowlarr answered HTTP 500"
    assert client.get(f"/api/v1/releases/{mbid(77)}/search").status_code == 404


def test_a_torrent_goes_to_the_client_once(shop, fake, tmp_path):
    client, s, c = shop
    r = client.post(f"{AT}/get", json={"id": find(client, "few seeds")})
    assert r.json() == {"group": mbid(1), "name": "An Album", "before": False}
    body = fake.adds[0]
    assert (
        b'name="category"\r\n\r\nmusic' in body
        and b'name="autoTMM"\r\n\r\ntrue' in body
        and torrent("An Album") in body
    )
    h = torrents.infohash(torrent("An Album"))
    far = client.get("/api/v1/releases/torrents")
    assert far.json() == {
        mbid(1): {"name": "An Album", "progress": 25, "done": False, "state": "waiting for peers", "folder": ""}
    }
    assert PASSKEY not in far.text
    fake.have[h] |= {"progress": 1, "state": "stalledUP"}
    assert client.get("/api/v1/releases/torrents").json()[mbid(1)]["folder"] == ""  # not in the downloads yet
    (tmp_path / "down" / "An Album").mkdir(parents=True)
    assert client.get("/api/v1/releases/torrents").json()[mbid(1)] | {"name": ""} == {
        "name": "", "progress": 100, "done": True, "state": "done", "folder": "An Album"}  # fmt: skip
    d = client.get("/api/v1/releases").json()
    assert d["out"] == [] and d["sent"][0]["torrent_name"] == "An Album"
    assert client.post(f"{AT}/get", json={"id": find(client, "few seeds")}).json()["before"] is True
    assert len(fake.adds) == 1
    event = c.execute("SELECT detail FROM events WHERE kind = 'release sent'").fetchone()["detail"]
    assert KEY not in event and PASSKEY not in event and "few seeds" in event
    fake.have.clear()
    assert client.get("/api/v1/releases/torrents").json()[mbid(1)]["state"] == "no longer there"
    client.post(f"{AT}/hide", json={"hidden": False})
    assert client.get("/api/v1/releases").json()["sent"] == []


def test_a_magnet_link_goes_as_it_is(shop, fake):
    client, _, _ = shop
    assert client.post(f"{AT}/get", json={"id": find(client, "magnet")}).status_code == 200
    assert b"magnet:?xt=urn:btih:" in fake.adds[0] and MAGNET_HASH in fake.have


def test_what_cannot_be_got_says_why_and_shows_no_key(shop, fake):
    client, s, _ = shop
    for title, word in (("away", "switch Redirect off"), ("login page", "is no .torrent")):
        r = client.post(f"{AT}/get", json={"id": find(client, title)})
        assert r.status_code == 502 and word in r.json()["detail"] and KEY not in r.text and PASSKEY not in r.text
    assert client.post(f"{AT}/get", json={"id": "0123"}).status_code == 410
    fake.ignores, torrents.ADDED_SECONDS, was = True, 0, torrents.ADDED_SECONDS
    try:
        r = client.post(f"{AT}/get", json={"id": find(client, "few seeds")})
    finally:
        torrents.ADDED_SECONDS = was
    assert r.status_code == 502 and "did not take" in r.json()["detail"]
    assert client.get("/api/v1/releases").json()["sent"] == [] and fake.have == {}


def test_a_client_that_wants_a_login(shop, fake):
    _, s, _ = shop
    fake.login = "right"
    fake.have[MAGNET_HASH] = {"hash": MAGNET_HASH, "progress": 0}
    with pytest.raises(Refused, match="HTTP 403"):
        torrents.Qbittorrent(s).torrents([MAGNET_HASH])
    with pytest.raises(Refused, match="refused the login"):
        torrents.Qbittorrent(replace(s, qbittorrent_user="app", qbittorrent_password="wrong"))
    right = replace(s, qbittorrent_user="app", qbittorrent_password="right")
    assert torrents.Qbittorrent(right).torrents([MAGNET_HASH])[MAGNET_HASH]["state"] == "downloading"
    assert "right" not in repr(right)


def test_hashes():
    b32 = "VOV2XK5LVOV2XK5LVOV2XK5LVOV2XK5L"
    assert torrents.take(None, f"magnet:?xt=urn:btih:{b32}")[0] == MAGNET_HASH
    assert len(torrents.infohash(b"d4:infod12:meta versioni2e4:name1:aee")) == 40


def test_without_its_settings_nothing_is_asked(site):
    client = TestClient(create_app(site[0]))
    put(site[1], site[0], entry(1, "New", date.today().isoformat()), today=date.today())
    assert client.get(f"{AT}/search").status_code == 409
    assert client.post(f"{AT}/get", json={"id": "0"}).status_code == 409
    assert client.get("/api/v1/releases/torrents").json() == {}
    page = client.get("/releases").text
    assert "Searching needs Prowlarr" in page and "<form>" not in page
    assert client.post("/api/v1/releases/follow", json={"artist": ONE, "follow": False}).json()["name"] == "One"
    assert client.get("/api/v1/releases").json()["out"] == []
    assert client.post("/api/v1/releases/follow", json={"artist": "x", "follow": False}).status_code == 422
    t = client.post("/api/v1/releases/check", json={}).json()["task"]
    assert client.post("/api/v1/releases/check", json={}).json()["task"] == t  # one at a time
