"""The Review page and its API: lists, a card, picks with If-Match, links
and manual details, the tasks (identify, import, undo, reimport) with
Idempotency-Key and dry_run, the scan route's limits, who is recorded, and
requests from another site refused."""

import json
import os
import re

import pytest
from fastapi.testclient import TestClient
from test_pipeline import settings_for

from yamlo import db, picks, review, tasks
from yamlo.pipeline import lock_holder
from yamlo.review import Refused
from yamlo.web import create_app
from yamlo.worker import Worker

ME = {"x-authentik-username": "alice"}
JSON = {"content-type": "application/json"}
MB1 = "11111111-2222-3333-4444-555555555555"
MB2 = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def add(conn, folder, artist, verdict=None, cands=(), facts=None):
    folder.mkdir(parents=True, exist_ok=True)
    aid = review.ensure_album(conn, str(folder), rel=os.path.relpath(folder, folder.parents[2]), artist_folder=artist)
    conn.execute("UPDATE albums SET verdict = ?, facts = ? WHERE id = ?",
                 (json.dumps(verdict or {}), json.dumps(facts or {}), aid))  # fmt: skip
    for rank, (source, rid, fields, ev) in enumerate(cands):
        conn.execute("INSERT INTO candidates (album_id, source, release_id, rank, fields, evidence)"
                     " VALUES (?, ?, ?, ?, ?, ?)",
                     (aid, source, rid, rank, json.dumps(fields), json.dumps(ev)))  # fmt: skip
    review.refresh(conn, aid)
    return aid


def mb(rid, title, n=3, lens=3, exact=()):
    return ("mb", rid, {"title": title, "year": 1999, "country": "XE", "format": "CD", "labels": ["Label One"],
                        "catnos": ["CAT-1"], "barcode": "123", "url": f"https://musicbrainz.org/release/{rid}",
                        "tracks": 3},
            {"exact": list(exact), "lens": lens, "titles": 3, "n": n, "tracks": 3, "count_ok": True, "year_ok": False,
             "notes": ["3/3 lengths"]})  # fmt: skip


def setup(tmp_path):
    s = settings_for(tmp_path, beets_library=None)
    conn = db.open_db(s.app_db)
    inbox = tmp_path / "inbox"
    ids = {}
    ids["auto"] = add(conn, inbox / "Band A" / "First Album", "Band A",
                      {"kind": "auto", "reason": "only release with disc id", "release": MB1, "links": []},
                      [mb(MB1, "First Album", exact=["disc id"])],
                      {"files": 3, "formats": ["flac"], "size_mb": 120.5, "nfo": "RIPPED BY NOBODY",
                       "nfo_name": "a.nfo"})  # fmt: skip
    conn.execute("INSERT INTO picks (album_id, kind, value, auto, summary, who, at)"
                 " VALUES (?, 'release', ?, 1, 'First', 'identify', ?)", (ids["auto"], MB1, db.now()))  # fmt: skip
    review.refresh(conn, ids["auto"])
    ids["album"] = add(conn, inbox / "Band A" / "Second Album", "Band A",
                       {"kind": "album", "reason": "2 editions", "album": {"title": "Second Album", "year": 2001,
                        "src": "mb", "id": "g1", "also": []}, "links": []},
                       [mb(MB1, "Second Album (JP)"), ("discogs", "4242", {"title": "Second Album", "year": 2002,
                        "labels": ["Label Two"], "catnos": ["LT-9"], "format": "CD", "tracks": 3},
                        {"exact": [], "lens": 2, "titles": 3, "n": 3, "tracks": 3, "count_ok": True}),
                        ("beets", MB2, {"album": "Second Album", "pct": 91.5, "year": 2001, "tracks": 4, "missing": 1,
                                        "label": "Label One", "catno": "CAT-2"},
                         {"scan_match": {"on": "back.jpg", "how": "catno", "text": "CAT-2"}})])  # fmt: skip
    ids["lost"] = add(conn, inbox / "Band A" / "Lost One", "Band A",
                      {"kind": "not-found", "reason": "not in the discography",
                       "links": [{"name": "MusicBrainz", "url": "https://musicbrainz.org/search?q=x"}]})  # fmt: skip
    ids["noartist"] = add(conn, inbox / "Band B" / "Mystery", "Band B",
                          {"kind": "no-artist", "reason": "no artist of that name", "links": []})  # fmt: skip
    ids["cd1"] = add(conn, inbox / "Band A" / "Box" / "CD1", "Band A", {"kind": "album", "reason": "box"})
    ids["cd2"] = add(conn, inbox / "Band A" / "Box" / "CD2", "Band A", {"kind": "album", "reason": "box"})
    ids["done"] = add(conn, inbox / "Band B" / "Done", "Band B")
    conn.execute("INSERT INTO picks (album_id, kind, value, who, at) VALUES (?, 'release', ?, 'bob', ?)",
                 (ids["done"], MB2, "2000-01-01T00:00:00+00:00"))  # fmt: skip
    picks.record(conn, ids["done"], None, "imported", MB2, 3, "3 verified")
    return s, conn, TestClient(create_app(s)), ids


def version(conn, aid):
    return conn.execute("SELECT version FROM albums WHERE id = ?", (aid,)).fetchone()["version"]


def status(conn, aid):
    return conn.execute("SELECT status FROM albums WHERE id = ?", (aid,)).fetchone()["status"]


def ntasks(conn):
    return conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]


# --- the page --------------------------------------------------------------------------------------------


def test_the_page_lists_artists_then_one_artists_cards(tmp_path):
    s, conn, client, ids = setup(tmp_path)
    page = client.get("/review", headers=ME)
    assert page.status_code == 200
    assert "Band A" in page.text and "Band B" in page.text and "alice" in page.text
    assert "First Album" not in page.text  # no cards before an artist is chosen
    a = client.get("/review", params={"artist": "Band A"}).text
    for text in ("First Album", "only release with disc id", f"https://musicbrainz.org/release/{MB1}",  # auto
                 "Second Album (JP)", "3/3 lengths", "91.5%", "1 missing", "matches the scan (cat. no. CAT-2)",
                 "https://www.discogs.com/release/4242", "disc id",  # album: candidates and evidence
                 "not-found", "search MusicBrainz",  # not-found and its links
                 "One set of 2 disc folders", "RIPPED BY NOBODY", "120 MB", "import the picked ones (1)"):  # fmt: skip
        assert text in a, text
    assert 'class="pill auto">auto' in a  # the auto pick is marked
    b = client.get("/review", params={"artist": "Band B"}).text
    assert "no-artist" in b and "no artist of that name" in b and "undo the import" in b and "3 verified" in b
    # filters: a verdict kind, a group, a search across artists
    assert "Mystery" not in client.get("/review", params={"artist": "Band B", "kind": "auto"}).text
    # the list of artists: an import beside each with picked cards, and no word of buttons it lacks
    assert re.findall(r'data-act="import" data-artist="([^"]+)" data-n="(\d+)"', page.text) == [("Band A", "1")]
    assert "import 1 picked</button>" in page.text and "import the picked ones" not in page.text
    # a search has the import too: on top for one artist, by each name for several
    one = client.get("/review", params={"q": "second"}).text
    assert re.search(r'class="main" data-act="import" data-artist="Band A" data-n="1"', one)
    assert one.count('data-act="import"') == 1 and "import the picked ones of Band A (1)" in one
    both = client.get("/review", params={"q": "band"}).text
    assert re.findall(r'class="(\w+)" data-act="import" data-artist="([^"]+)"', both) == [("choose", "Band A")]
    found = client.get("/review", params={"q": "myst"}).text
    assert "Mystery" in found and "First Album" not in found
    only = client.get("/review", params={"group": "done"}).text
    assert "Band B" in only and "Band A" not in only.split("<h2>Artists")[1]


def test_later_runs_are_one_artist_and_the_finished_are_hidden(tmp_path):
    s, conn, client, ids = setup(tmp_path)
    inbox = tmp_path / "inbox"
    conn.execute("INSERT INTO artists (name, updated) VALUES ('Band C', ?)", (db.now(),))
    runs = {"Band A (2)": "Third Album", "Band C (2)": "Alone", "Band D (2)": "Own Number"}
    for name, album in runs.items():
        ids[name] = add(conn, inbox / name / album, name)
    more = add(conn, inbox / "Band A (3)" / "Fourth Album", "Band A (3)")
    conn.execute("INSERT INTO picks (album_id, kind, value, who, at) VALUES (?, 'release', ?, 'bob', ?)",
                 (ids["Band A (2)"], MB2, db.now()))  # fmt: skip
    review.refresh(conn, ids["Band A (2)"])
    for aid in (more, ids["Band C (2)"], ids["noartist"]):
        picks.record(conn, aid, None, "imported", MB2, 3, "3 verified")

    def listed(**params):
        page = client.get("/review", params=params).text.split("<h2>Artists")[1]
        return re.findall(r'<tr><td><a href="[^"]*">([^<]+)</a>', page)

    # one row per artist; the number stays where no artist has the name without it
    assert listed() == ["Band A", "Band D (2)"]
    page = client.get("/review").text
    assert "2 finished, not shown" in page and 'href="/review?finished=true"' in page
    assert listed(finished=True) == ["Band A", "Band B", "Band C", "Band D (2)"]
    assert listed(group="done") == ["Band A", "Band B", "Band C"]  # a status asked for hides nobody
    arts = {a["artist"]: a for a in client.get("/api/v1/review/artists").json()}
    assert arts["Band A"]["folders"] == ["Band A", "Band A (2)", "Band A (3)"]
    assert arts["Band A"]["total"] == 7 and arts["Band A"]["done"] == 1 and arts["Band B"]["open"] == 0
    # an artist is every run; a run's own name is that run
    one = client.get("/review", params={"artist": "Band A"}).text
    assert "First Album" in one and "Third Album" in one and "Fourth Album" in one
    assert "/audit/Band%20A%20%282%29" in one
    run = client.get("/review", params={"artist": "Band A (2)"}).text
    assert "Third Album" in run and "First Album" not in run and "Fourth Album" not in run
    assert client.get("/api/v1/albums", params={"artist": "Band A"}).json()["total"] == 7
    assert client.get("/api/v1/albums", params={"artist": "Band A (2)"}).json()["total"] == 1
    assert client.get("/api/v1/picks", params={"artist": "Band A"}).json()["total"] == 2
    # a search has one heading per artist
    found = client.get("/review", params={"q": "album"}).text
    assert len(re.findall(r'<h2><a href="/review[^"]*">Band A</a>', found)) == 1
    # the import takes the picked cards of every run it names
    assert re.findall(r'data-artist="([^"]+)" data-n="(\d+)"', page) == [("Band A", "2")]
    plan = client.post("/api/v1/picks/import", params={"dry_run": True}, json={"artist": "Band A"}, headers=ME).json()
    assert {a["id"] for a in plan["albums"]} == {ids["auto"], ids["Band A (2)"]}
    plan = client.post("/api/v1/picks/import", params={"dry_run": True}, json={"artist": "Band A (2)"}, headers=ME)
    assert [a["id"] for a in plan.json()["albums"]] == [ids["Band A (2)"]]


def test_the_page_pages_an_artist_with_many_cards(tmp_path, monkeypatch):
    s, conn, client, ids = setup(tmp_path)
    from yamlo import review_web

    monkeypatch.setattr(review_web, "PAGE", 2)
    first = client.get("/review", params={"artist": "Band A"}).text
    assert "page 1 of 2" in first
    second = client.get("/review", params={"artist": "Band A", "page": 2}).text
    # the disc set stays on one page
    assert ("CD1" in first) == ("CD2" in first) and ("CD1" in second) == ("CD2" in second)


# --- reading -----------------------------------------------------------------------------------------------


def test_the_list_and_one_card(tmp_path):
    s, conn, client, ids = setup(tmp_path)
    r = client.get("/api/v1/albums", params={"artist": "Band A"}).json()
    assert r["total"] == 5 and r["counts"]["groups"]["auto"] == 1 and r["counts"]["status"]["waiting"] == 4
    assert {a["id"] for a in r["albums"]} == {ids[k] for k in ("auto", "album", "lost", "cd1", "cd2")}
    assert client.get("/api/v1/albums", params={"kind": "no-artist"}).json()["albums"][0]["id"] == ids["noartist"]
    assert client.get("/api/v1/albums", params={"status": "imported"}).json()["total"] == 1
    assert client.get("/api/v1/albums", params={"kind": "nonsense"}).json()["rule"] == "bad-filter"
    one = client.get(f"/api/v1/albums/{ids['album']}")
    assert one.headers["etag"] == f'"{one.json()["version"]}"'
    c = one.json()
    assert [x["source"] for x in c["candidates"]] == ["mb", "discogs", "beets"]
    assert c["candidates"][1]["kind"] == "discogs" and c["candidates"][2]["evidence"]["scan_match"]["text"] == "CAT-2"
    assert c["verdict"]["kind"] == "album" and c["results"] == [] and c["pick"] is None
    assert [x["id"] for x in client.get(f"/api/v1/albums/{ids['cd2']}").json()["set"]] == [ids["cd1"], ids["cd2"]]
    gone = client.get("/api/v1/albums/nope")
    assert gone.status_code == 404 and gone.json()["rule"] == "no-such-card"
    arts = client.get("/api/v1/review/artists").json()
    a = next(x for x in arts if x["artist"] == "Band A")
    assert (a["total"], a["todo"], a["auto"], a["done"]) == (5, 4, 1, 0)
    assert [x["artist"] for x in client.get("/api/v1/review/artists", params={"group": "done"}).json()] == ["Band B"]


def test_picks_results_and_events_since(tmp_path):
    s, conn, client, ids = setup(tmp_path)
    p = client.get("/api/v1/picks").json()
    assert p["total"] == 2 and {x["album_id"] for x in p["picks"]} == {ids["auto"], ids["done"]}
    assert client.get("/api/v1/picks", params={"auto": True}).json()["picks"][0]["auto"] is True
    res = client.get("/api/v1/results").json()
    assert [(r["album_id"], r["status"]) for r in res] == [(ids["done"], "imported")]
    assert client.get("/api/v1/results", params={"since": res[-1]["id"]}).json() == []
    assert client.get("/api/v1/results", params={"since": "1999-01-01T00:00:00+00:00"}).json() == res
    client.put(f"/api/v1/albums/{ids['lost']}/pick", json={"kind": "skip"},
               headers={**ME, "if-match": str(version(conn, ids["lost"]))})  # fmt: skip
    ev = client.get("/api/v1/events").json()
    last = ev[-1]
    assert (last["kind"], last["who"], last["detail"]["album"]) == ("pick", "alice", ids["lost"])
    assert client.get("/api/v1/events", params={"since": last["id"]}).json() == []


# --- picks -------------------------------------------------------------------------------------------------


def test_a_pick_needs_the_cards_version(tmp_path):
    s, conn, client, ids = setup(tmp_path)
    aid, v = ids["album"], version(conn, ids["album"])
    url = f"/api/v1/albums/{aid}/pick"
    body = {"kind": "release", "value": MB1, "summary": "JP"}
    r = client.put(url, json=body, headers=ME)
    assert r.status_code == 428 and r.json()["rule"] == "if-match-required"
    r = client.put(url, json=body, headers={**ME, "if-match": str(v + 5)})
    assert r.status_code == 409 and r.json() == {"detail": r.json()["detail"], "rule": "version-changed", "version": v}
    dry = client.put(url, params={"dry_run": True}, json=body, headers={**ME, "if-match": f'"{v}"'})
    assert dry.json()["dry_run"] is True and version(conn, aid) == v and status(conn, aid) == "waiting"
    ok = client.put(url, json=body, headers={**ME, "if-match": f'"{v}"'})
    assert ok.status_code == 200, ok.text
    assert ok.json()["status"] == "picked" and ok.json()["version"] == version(conn, aid) > v
    row = conn.execute("SELECT * FROM picks WHERE album_id = ?", (aid,)).fetchone()
    assert (row["kind"], row["value"], row["who"], row["auto"], row["summary"]) == ("release", MB1, "alice", 0, "JP")
    ev = conn.execute("SELECT who, detail FROM events WHERE kind = 'pick'").fetchone()
    assert ev["who"] == "alice" and json.loads(ev["detail"])["album"] == aid
    # the version it was read at is stale now
    again = client.put(url, json={"kind": "skip"}, headers={**ME, "if-match": str(v)})
    assert again.status_code == 409 and again.json()["version"] == version(conn, aid)


def test_skip_clear_and_an_imported_card(tmp_path):
    s, conn, client, ids = setup(tmp_path)
    aid = ids["lost"]
    url = f"/api/v1/albums/{aid}/pick"
    assert (
        client.put(url, json={"kind": "skip"}, headers={**ME, "if-match": str(version(conn, aid))}).status_code == 200
    )
    assert status(conn, aid) == "skipped"
    r = client.delete(url, headers={**ME, **JSON, "if-match": str(version(conn, aid))})
    assert r.status_code == 200 and r.json()["pick"] is None and status(conn, aid) == "waiting"
    r = client.delete(url, headers={**ME, **JSON, "if-match": str(version(conn, aid))})
    assert r.status_code == 409 and r.json()["rule"] == "not-picked"
    done = ids["done"]
    r = client.put(
        f"/api/v1/albums/{done}/pick", json={"kind": "skip"}, headers={**ME, "if-match": str(version(conn, done))}
    )
    assert r.status_code == 409 and r.json()["rule"] == "done-already"
    assert conn.execute("SELECT who FROM events WHERE kind = 'pick cleared'").fetchone()["who"] == "alice"


@pytest.mark.parametrize(
    "text,want",
    [
        (f"https://musicbrainz.org/release/{MB1}", ("release", MB1)),
        (f"https://beta.musicbrainz.org/release/{MB1.upper()}/discids", ("release", MB1)),
        (f"  {MB1}  ", ("release", MB1)),
        ("musicbrainz.org/release/" + MB2, ("release", MB2)),
        ("https://www.discogs.com/release/123456-Some-Band-Some-Album", ("discogs", "123456")),
        ("https://www.discogs.com/Some-Band-Some-Album/release/77", ("discogs", "77")),
        ("https://www.discogs.com/fr/release/5", ("discogs", "5")),
        ("discogs:42", ("discogs", "42")),
        ("https://someband.bandcamp.com/album/tones?from=x", ("bandcamp", "https://someband.bandcamp.com/album/tones")),
    ],
)
def test_links_parse(text, want):
    assert review.parse_link(text) == want


@pytest.mark.parametrize(
    "text,why",
    [
        ("", "no link"),
        ("hello there", "none of the sites"),
        ("https://example.com/release/" + MB1, "none of the sites"),
        ("https://musicbrainz.org/release-group/" + MB1, "release group"),
        ("https://musicbrainz.org/artist/" + MB1, "not to a release"),
        ("https://www.discogs.com/master/99-X", "master"),
        ("https://someband.bandcamp.com/track/one", "not to an album"),
        ("ftp://musicbrainz.org/release/" + MB1, "not a link"),
    ],
)
def test_junk_links_are_refused_with_the_reason(text, why):
    with pytest.raises(Refused) as e:
        review.parse_link(text)
    assert e.value.rule == "bad-link" and e.value.status == 422 and why in e.value.detail


def test_links_through_the_api(tmp_path):
    s, conn, client, ids = setup(tmp_path)
    aid = ids["lost"]
    url = f"/api/v1/albums/{aid}/pick"
    r = client.put(
        url, json={"link": "https://www.discogs.com/master/1"}, headers={**ME, "if-match": str(version(conn, aid))}
    )
    assert r.status_code == 422 and r.json()["rule"] == "bad-link" and "master" in r.json()["detail"]
    r = client.put(
        url, json={"kind": "release", "value": "discogs:5"}, headers={**ME, "if-match": str(version(conn, aid))}
    )
    assert r.status_code == 422 and r.json()["rule"] == "bad-link"
    r = client.put(
        url, json={"link": "https://x.bandcamp.com/album/y"}, headers={**ME, "if-match": str(version(conn, aid))}
    )
    assert r.status_code == 200 and r.json()["pick"] == {"kind": "bandcamp", "value": "https://x.bandcamp.com/album/y"}
    r = client.put(url, json={"kind": "discogs", "value": "77"}, headers={**ME, "if-match": str(version(conn, aid))})
    assert r.json()["pick"] == {"kind": "discogs", "value": "77"}
    r = client.put(url, json={"kind": "keep"}, headers={**ME, "if-match": str(version(conn, aid))})
    assert r.status_code == 422 and r.json()["rule"] == "bad-pick"


def test_manual_details_are_checked(tmp_path):
    s, conn, client, ids = setup(tmp_path)
    aid = ids["lost"]
    url = f"/api/v1/albums/{aid}/pick"
    good = {"artist": "Tone Maker", "album": "Sines", "date": "2001-02-03",
            "tracks": [{"title": "One", "seconds": 61.5}, {"title": "Two"}]}  # fmt: skip
    bad = [({**good, "album": ""}, "album is missing"), ({**good, "tracks": []}, "tracks"),
           ({**good, "tracks": [{"title": "One", "seconds": "1:01"}]}, "seconds"),
           ({**good, "tracks": [{"seconds": 3}]}, "track 1 has no title"), ({**good, "date": "soon"}, "date"),
           ("not json", "not JSON"), ([1, 2], "not an object")]  # fmt: skip
    for value, why in bad:
        r = client.put(
            url, json={"kind": "manual", "value": value}, headers={**ME, "if-match": str(version(conn, aid))}
        )
        assert r.status_code == 422 and r.json()["rule"] == "bad-manual" and why in r.json()["detail"], (
            value,
            r.json(),
        )
    r = client.put(url, json={"kind": "manual", "value": good}, headers={**ME, "if-match": str(version(conn, aid))})
    assert r.status_code == 200
    stored = conn.execute("SELECT kind, value FROM picks WHERE album_id = ?", (aid,)).fetchone()
    assert stored["kind"] == "manual" and json.loads(stored["value"]) == good
    # the importer reads it as inline JSON
    assert picks.manual_info(stored["value"], s)[0] == good


# --- tasks -------------------------------------------------------------------------------------------------


def test_identify_a_card_and_its_disc_set(tmp_path):
    s, conn, client, ids = setup(tmp_path)
    url = f"/api/v1/albums/{ids['cd1']}/identify"
    dry = client.post(url, params={"dry_run": True}, json={}, headers=ME).json()
    assert sorted(dry["albums"]) == sorted([ids["cd1"], ids["cd2"]]) and ntasks(conn) == 0
    one = client.post(url, json={}, headers={**ME, "idempotency-key": "k-1"}).json()
    same = client.post(url, json={}, headers={**ME, "idempotency-key": "k-1"}).json()
    assert one["task"] == same["task"] and same["replayed"] is True and ntasks(conn) == 1
    t = tasks.get(conn, one["task"])
    assert (t["kind"], t["who"], json.loads(t["args"])) == ("identify", "alice", {"albums": [ids["cd1"]]})
    # the same key on another route is refused
    r = client.post(f"/api/v1/albums/{ids['cd2']}/identify", json={}, headers={**ME, "idempotency-key": "k-1"})
    assert r.status_code == 409 and r.json()["rule"] == "idempotency-key-reused"


def test_import_the_picks(tmp_path):
    s, conn, client, ids = setup(tmp_path)
    dry = client.post("/api/v1/picks/import", params={"dry_run": True}, json={}, headers=ME).json()
    assert [(a["id"], a["kind"], a["value"]) for a in dry["albums"]] == [(ids["auto"], "release", MB1)]
    assert ntasks(conn) == 0
    dry = client.post("/api/v1/picks/import", params={"dry_run": True}, json={"albums": [ids["done"], ids["lost"]]},
                      headers=ME).json()  # fmt: skip
    assert dry["albums"] == [] and dry["skipped"] == {ids["done"]: "imported already: undo it first",
                                                      ids["lost"]: "no release picked"}  # fmt: skip
    r = client.post("/api/v1/picks/import", json={"artist": "Band B"}, headers=ME)
    assert r.status_code == 409 and r.json()["rule"] == "nothing-picked"
    a = client.post("/api/v1/picks/import", json={"artist": "Band A"}, headers={**ME, "idempotency-key": "imp"}).json()
    b = client.post("/api/v1/picks/import", json={"artist": "Band A"}, headers={**ME, "idempotency-key": "imp"}).json()
    assert a["task"] == b["task"] and ntasks(conn) == 1
    t = tasks.get(conn, a["task"])
    assert (t["kind"], t["who"], json.loads(t["args"])) == (picks.KIND, "alice", {"albums": [ids["auto"]]})
    c = client.post("/api/v1/picks/import", json={}, headers=ME).json()
    assert json.loads(tasks.get(conn, c["task"])["args"]) == {} and ntasks(conn) == 2


def test_undo_and_reimport_are_tasks(tmp_path):
    s, conn, client, ids = setup(tmp_path)
    r = client.post(f"/api/v1/albums/{ids['album']}/undo", json={}, headers=ME)
    assert r.status_code == 409 and r.json()["rule"] == "not-imported"
    r = client.post(f"/api/v1/albums/{ids['lost']}/reimport", json={}, headers=ME)
    assert r.status_code == 409 and r.json()["rule"] == "not-picked"
    url = f"/api/v1/albums/{ids['done']}/undo"
    dry = client.post(url, params={"dry_run": True}, json={}, headers=ME).json()
    assert dry["moves_files"] is True and ntasks(conn) == 0
    one = client.post(url, json={}, headers={**ME, "idempotency-key": "u"}).json()
    assert client.post(url, json={}, headers={**ME, "idempotency-key": "u"}).json()["task"] == one["task"]
    t = tasks.get(conn, one["task"])
    assert (t["kind"], t["who"], json.loads(t["args"])) == ("undo", "alice", {"album": ids["done"]})
    r = client.post(f"/api/v1/albums/{ids['done']}/reimport", json={}, headers=ME)
    assert r.status_code == 409 and r.json()["rule"] == "task-open"
    conn.execute("UPDATE tasks SET state = 'done'")
    re = client.post(f"/api/v1/albums/{ids['done']}/reimport", json={}, headers=ME).json()
    assert tasks.get(conn, re["task"])["kind"] == "reimport"


def test_an_undo_the_move_log_does_not_know_stops_and_moves_nothing(tmp_path):
    s, conn, client, ids = setup(tmp_path)
    w = Worker(s, name="w")
    tid = picks.queue_card(conn, "undo", ids["done"], who="alice")
    assert w.run_once() == "stopped"
    t = tasks.get(conn, tid)
    assert t["note"].startswith("undo refused: no files moved") and lock_holder(str(tmp_path / "work")) == ""
    assert status(conn, ids["done"]) == "imported"
    tid = picks.queue_card(conn, "reimport", ids["done"], who="alice")
    assert w.run_once() == "stopped" and tasks.get(conn, tid)["note"].startswith("reimport refused")
    with pytest.raises(ValueError):
        picks.queue_card(conn, "artist", ids["done"])


# --- scans ---------------------------------------------------------------------------------------------------


def test_scans_are_served_from_the_cards_folder_only(tmp_path):
    s, conn, client, ids = setup(tmp_path)
    folder = tmp_path / "inbox" / "Band A" / "Second Album"
    (folder / "Scans").mkdir()
    (folder / "Scans" / "back.jpg").write_bytes(b"\xff\xd8\xff\xe0 jpeg")
    (folder / "notes.txt").write_text("text")
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "private.jpg").write_bytes(b"\xff\xd8 not yours")
    (folder / "Scans" / "link.jpg").symlink_to(outside / "private.jpg")
    (folder / "Scans" / "dir").symlink_to(outside)
    base = f"/api/v1/albums/{ids['album']}/scans/"
    r = client.get(base + "Scans/back.jpg")
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg" and r.content.startswith(b"\xff\xd8")
    for path, rule in (("Scans/link.jpg", "outside-folder"), ("Scans/dir/private.jpg", "outside-folder"),
                       ("%2E%2E/%2E%2E/%2E%2E/elsewhere/private.jpg", "outside-folder"),
                       ("Scans%2F..%2F..%2F..%2F..%2Felsewhere%2Fprivate.jpg", "outside-folder"),
                       ("notes.txt", "not-an-image"), ("", "outside-folder")):  # fmt: skip
        r = client.get(base + path)
        assert r.status_code in (403, 404) and r.json().get("rule") == rule, (path, r.status_code, r.text)
    assert client.get(base + "Scans/none.jpg").status_code == 404
    # the card lists its scans; the page shows them
    c = client.get(f"/api/v1/albums/{ids['album']}").json()
    assert {x["path"] for x in c["scans"]} >= {"Scans/back.jpg"}
    assert "scans/Scans/back.jpg" in client.get("/review", params={"artist": "Band A"}).text


# --- the rules of the web side ---------------------------------------------------------------------------------


def test_another_sites_request_is_refused(tmp_path):
    s, conn, client, ids = setup(tmp_path)
    aid = ids["lost"]
    v = str(version(conn, aid))
    # a form posted from another site: no JSON, another origin
    r = client.put(f"/api/v1/albums/{aid}/pick", content="kind=skip",
                   headers={**ME, "if-match": v, "content-type": "application/x-www-form-urlencoded",
                            "origin": "https://evil.example"})  # fmt: skip
    assert r.status_code == 403 and r.json()["rule"] == "same-origin"
    r = client.post("/api/v1/picks/import", content="x", headers={**ME, "content-type": "text/plain"})
    assert r.status_code == 403
    r = client.post(f"/api/v1/albums/{ids['done']}/undo", json={}, headers={**ME, "origin": "https://evil.example"})
    assert r.status_code == 403
    assert conn.execute("SELECT COUNT(*) FROM picks WHERE album_id = ?", (aid,)).fetchone()[0] == 0
    assert ntasks(conn) == 0
    r = client.put(f"/api/v1/albums/{aid}/pick", json={"kind": "skip"},
                   headers={**ME, "if-match": v, "origin": "http://testserver"})  # fmt: skip
    assert r.status_code == 200


def test_the_routes_are_in_the_openapi_document(tmp_path):
    s, conn, client, ids = setup(tmp_path)
    spec = client.get("/api/v1/openapi.json").json()["paths"]
    for path in ("/api/v1/albums", "/api/v1/albums/{aid}", "/api/v1/albums/{aid}/pick", "/api/v1/albums/{aid}/identify",
                 "/api/v1/albums/{aid}/undo", "/api/v1/albums/{aid}/reimport", "/api/v1/picks/import", "/api/v1/picks",
                 "/api/v1/results", "/api/v1/events", "/api/v1/review/artists"):  # fmt: skip
        assert path in spec, path
    assert "put" in spec["/api/v1/albums/{aid}/pick"] and "delete" in spec["/api/v1/albums/{aid}/pick"]
