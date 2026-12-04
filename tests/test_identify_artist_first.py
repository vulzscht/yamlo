"""Artist-first identification: the folding, each verdict on synthetic
MusicBrainz and Discogs answers (no network), the box rule, the task's
writes (a person's pick is never replaced; a restart redoes nothing), the
Discogs token, and the response cache."""

import json
import wave
from types import SimpleNamespace

import pytest

from yamlo import db, net, review, tasks
from yamlo.identify import artist_first as af
from yamlo.identify import facts as facts_mod
from yamlo.identify import task as id_task
from yamlo.identify.fold import alnum, latin, norm, sim, split_title, year_of
from yamlo.identify.toc import from_sectors
from yamlo.settings import load

ARTIST = "Тихий Сад"
ALBUM_DIR = "[1991] Ночной Поезд (Переиздание 2004)"
LENGTHS = [200.0, 180.0, 240.0]

# ---- folding


def test_norm_folds_case_yo_and_punctuation():
    assert norm("Ёлка & Co.") == "елка and co"
    assert norm("  A--B__c ") == "a b c"


def test_latin_folds_romanisations_alike():
    assert latin(norm("Ещё раз")) == latin(norm("Yeshchyo Raz"))
    assert sim("Ещё раз", "Yeshchyo Raz") == 1.0
    assert sim("Ночной поезд", "Nochnoy Poezd") > 0.9
    assert sim("Ночной поезд", "Утренний свет") < 0.6
    assert sim("", "x") == 0.0


def test_split_title_takes_the_years_and_edition_notes_apart():
    assert split_title(ALBUM_DIR) == ("Ночной Поезд", 1991, 2004, ["Переиздание 2004"])
    assert split_title("Title (Remastered 2010)") == ("Title", None, 2010, ["Remastered 2010"])
    assert split_title("Title - 1990")[:2] == ("Title", 1990)
    assert split_title("Title (1990)")[:2] == ("Title", 1990)
    assert split_title("Title CD 2")[0] == "Title"
    assert year_of("2004-05-01") == 2004 and year_of("no year") is None
    assert alnum("abc-123 x") == "ABC123X"


# ---- folder facts


def test_folder_facts_reads_files_logs_and_cues(tmp_path):
    d = tmp_path / "album"
    d.mkdir()
    with wave.open(str(d / "01 One.wav"), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(44100)
        w.writeframes(b"\0\0" * 44100)
    (d / "rip.log").write_text(
        "     Track |   Start  |  Length  | Start sector | End sector\n"
        "        1  |  0:00.00 |  3:20.00 |         0    |    14999\n"
        "        2  |  3:20.00 |  3:00.00 |     15000    |    28499\n\n",
        encoding="utf-8",
    )
    (d / "album.cue").write_text('CATALOG 4006381333931\nFILE "x.wav" WAVE\n', encoding="utf-8")
    (d / "scans").mkdir()
    (d / "scans" / "02 Hidden.wav").write_bytes(b"")
    f = facts_mod.folder_facts(str(d))
    assert [x["p"] for x in f["files"]] == ["01 One.wav"]
    assert f["files"][0]["len"] == 1.0 and f["files"][0]["sr"] == 44100
    assert f["tocs"][0]["discid"] == from_sectors([0, 15000], 28499)[0]
    assert f["barcodes"] == [{"on": "album.cue", "barcode": "4006381333931"}]
    assert facts_mod.folder_facts(str(tmp_path / "nothing"))["err"] == "missing"


# ---- a fake world: MusicBrainz and Discogs answers by path


class Fake:
    """Answers get_json like net.Client, from a routing function; counts
    requests and keeps what was asked."""

    def __init__(self, route, token=""):
        self.route = route
        self.discogs_token = token
        self.requests = 0
        self.cached = 0
        self.seen: list[str] = []

    def get_json(self, url, params=None, headers=None):
        self.requests += 1
        self.seen.append(url)
        r = self.route(url, dict(params or {}))
        if isinstance(r, Exception):
            raise r
        return r


def mb_release(rid, date, lengths, discid=None):
    """A release with its media: lengths flat for one disc, a list of lists
    for several; the Disc ID goes on the first."""
    media = []
    for i, lens in enumerate(lengths if isinstance(lengths[0], list) else [lengths]):
        media.append({"format": "CD", "discs": [{"id": discid}] if discid and i == 0 else [],
                      "tracks": [{"position": j + 1, "title": f"T{j + 1}", "length": int(x * 1000)}
                                 for j, x in enumerate(lens)]})  # fmt: skip
    return {"id": rid, "title": "Ночной поезд", "date": date, "country": "XX", "barcode": "",
            "label-info": [{"catalog-number": "LBL-01", "label": {"name": "Label"}}], "media": media}  # fmt: skip


def world(groups=None, releases=None, artists=True, discogs=None, discogs_error=None):
    groups = groups if groups is not None else [{"id": "rg1", "title": "Ночной поезд", "first-release-date": "1991",
                                                 "primary-type": "Album"}]  # fmt: skip
    releases = releases or {}
    found = [{"id": "a1", "name": "Тихий сад", "sort-name": "Tikhiy Sad", "score": 100}] if artists else []

    def route(url, params):
        if url.startswith(net.DISCOGS):
            if discogs_error is not None:
                return discogs_error
            return (discogs or {}).get(url[len(net.DISCOGS) + 1 :], {})
        path = url[len(net.MUSICBRAINZ) + 1 :]
        if path == "artist":
            return {"artists": found}
        if path == "release-group":
            return {"release-groups": groups, "release-group-count": len(groups)}
        if path == "release" and "release-group" in params:
            rs = releases.get(params["release-group"], [])
            return {"releases": rs, "release-count": len(rs)}
        if path == "release":
            return {"releases": []}
        return {}

    return route


def files(lengths, artist=ARTIST, album="Ночной поезд"):
    return [{"p": f"{i + 1:02d} T{i + 1}.flac", "tn": str(i + 1), "title": f"T{i + 1}", "len": x, "artist": artist,
             "album": album} for i, x in enumerate(lengths)]  # fmt: skip


def view(name=ALBUM_DIR, lengths=LENGTHS, rel=None, **facts):
    card = {"folder": f"/in/{ARTIST}/{name}", "rel": rel or f"{ARTIST}/{name}", "name": name.split("/")[-1],
            "artist_folder": ARTIST}  # fmt: skip
    return af.card_view(card, {"files": files(lengths), **facts})


def run_decide(route, v, token=""):
    web = af.Web(Fake(route, token), discogs=bool(token))
    art = af.resolve_artist(web, v["artists"], v["titles"][:1])
    return af.decide(web, v, art), web


# ---- verdicts


def test_auto_on_every_track_length():
    rels = {"rg1": [mb_release("r2004", "2004", [200, 181, 239]), mb_release("r1991", "1991", [200, 150, 240])]}
    out, web = run_decide(world(releases=rels), view())
    assert out["verdict"] == "auto" and out["pick"] == "r2004", out["why"]
    assert "every track length" in out["why"] and web.failures == 0
    assert [e["id"] for e in out["editions"]] == ["r2004", "r1991"]


def test_auto_on_the_disc_id_with_a_gap_named():
    rels = {"rg1": [mb_release("r1", "2004", [200, 181, 239, 100], discid="DISC-1"),
                    mb_release("r2", "2004", [200, 181, 239, 100])]}  # fmt: skip
    v = view(lengths=[200, 181, 100], tocs=[{"discid": "DISC-1"}])
    v["tracks"][2]["tn"] = 4  # tracks 1, 2 and 4: track 3 is missing
    out, _ = run_decide(world(releases=rels), v)
    assert out["verdict"] == "auto" and out["pick"] == "r1"
    assert out["why"].startswith("only release with disc id") and "3 of 4, missing 3" in out["why"]


def test_a_tie_nothing_settles_stays_album():
    rels = {"rg1": [mb_release("ra", "1999", [200, 180, 240]), mb_release("rb", "2001", [201, 179, 240])]}
    out, _ = run_decide(world(releases=rels), view(name="Ночной Поезд"))
    assert out["verdict"] == "album" and out["pick"] is None
    assert "2 with every track length" in out["why"]


def test_the_edition_year_settles_a_tie():
    rels = {"rg1": [mb_release("ra", "1991", [200, 180, 240]), mb_release("rb", "2004", [201, 179, 240])]}
    out, _ = run_decide(world(releases=rels), view())
    assert out["verdict"] == "auto" and out["pick"] == "rb" and "2004 edition" in out["why"]


def test_not_found_gives_search_links_not_neighbours():
    groups = [{"id": "rg9", "title": "Совсем другое", "first-release-date": "1995"}]
    out, _ = run_decide(world(groups=groups), view())
    assert out["verdict"] == "not-found" and out["editions"] == []
    assert [x["name"] for x in out["links"]] == ["MusicBrainz", "Discogs"]


def test_no_artist():
    out, _ = run_decide(world(artists=False), view())
    assert out["verdict"] == "no-artist" and out["links"]


DG = {
    "database/search": {"results": [{"id": 7, "title": "Тихий Сад (2)"}]},
    "artists/7/releases": {
        "releases": [{"type": "master", "id": 70, "title": "Ночной Поезд", "year": 1991, "role": "Main"}],
        "pagination": {"pages": 1},
    },  # fmt: skip
    "masters/70/versions": {"versions": [{"id": 701, "released": "2004", "format": "CD"}]},
    "releases/701": {
        "title": "Ночной Поезд",
        "released": "2004",
        "country": "XX",
        "formats": [{"name": "CD"}],
        "labels": [{"name": "Label", "catno": "LBL 001"}],
        "uri": "https://www.discogs.com/release/701",
        "tracklist": [
            {"position": str(i + 1), "title": f"T{i + 1}", "duration": d, "type_": "track"}
            for i, d in enumerate(["3:20", "3:00", "4:01"])
        ],
    },  # fmt: skip
}


def test_discogs_fills_in_what_musicbrainz_lacks():
    no_album = [{"id": "rg9", "title": "Совсем другое", "first-release-date": "1995"}]
    out, web = run_decide(world(groups=no_album, discogs=DG), view(), token="t0ken")
    assert out["verdict"] == "auto" and out["pick"] == "discogs:701", out["why"]
    assert web.failures == 0


def test_without_a_token_discogs_is_skipped_not_an_error():
    no_album = [{"id": "rg9", "title": "Совсем другое", "first-release-date": "1995"}]
    fake = Fake(world(groups=no_album, discogs=DG))
    web = af.Web(fake, discogs=False)
    v = view()
    out = af.decide(web, v, af.resolve_artist(web, v["artists"], v["titles"][:1]))
    assert out["verdict"] == "not-found" and web.failures == 0
    assert web.stats["discogs: skipped (artists)"] == 1
    assert not any(u.startswith(net.DISCOGS) for u in fake.seen)


def test_a_discogs_401_is_skipped_not_an_error():
    no_album = [{"id": "rg9", "title": "Совсем другое", "first-release-date": "1995"}]
    err = net.NetError("api.discogs.com: HTTP 401", 401)
    out, web = run_decide(world(groups=no_album, discogs_error=err), view(), token="bad")
    assert out["verdict"] == "not-found" and web.failures == 0 and web.discogs is False
    assert web.stats["discogs: 401, skipped from then on"] == 1


def test_a_failed_question_is_counted():
    def route(url, params):
        return net.NetError("musicbrainz.org: HTTP 503 after 4 attempts", 503)

    web = af.Web(Fake(route), discogs=False)
    v = view()
    af.resolve_artist(web, v["artists"], v["titles"][:1])
    assert web.failures == 1


# ---- the box rule


def test_box_rule_needs_every_disc_on_one_release(tmp_path):
    box = tmp_path / "Box"
    outs = {str(box / "CD 1"): {"verdict": "auto", "pick": "r1", "why": "x"},
            str(box / "CD 2"): {"verdict": "auto", "pick": "r1", "why": "y"},
            str(tmp_path / "Single"): {"verdict": "auto", "pick": "r5", "why": "z"}}  # fmt: skip
    assert af.box_rule(outs) == 0
    outs[str(box / "CD 2")]["pick"] = "r2"
    assert af.box_rule(outs) == 2
    assert {o["verdict"] for f, o in outs.items() if "Box" in f} == {"album"}
    assert outs[str(box / "CD 1")]["box_pick"] == "r1" and "whole set" in outs[str(box / "CD 1")]["why"]
    assert outs[str(tmp_path / "Single")]["verdict"] == "auto"


def test_box_rule_counts_disc_folders_on_disk(tmp_path):
    (tmp_path / "Box" / "CD 1").mkdir(parents=True)
    (tmp_path / "Box" / "CD 2").mkdir()
    (tmp_path / "Box" / "CD 2" / "01.flac").write_bytes(b"x")
    outs = {str(tmp_path / "Box" / "CD 1"): {"verdict": "auto", "pick": "r1", "why": "x"}}
    assert af.box_rule(outs) == 1 and "1 of 2 auto-picked" in outs[str(tmp_path / "Box" / "CD 1")]["why"]


# ---- the task


@pytest.fixture
def cards(tmp_path, monkeypatch):
    conn = db.open_db(tmp_path / "app.db")
    facts = {}

    def add(rel, lengths, **card):
        folder = tmp_path / "in" / rel
        folder.mkdir(parents=True, exist_ok=True)
        aid = review.ensure_album(conn, str(folder), rel=rel, artist_folder=rel.split("/")[0],
                                  name=rel.split("/")[-1])  # fmt: skip
        conn.execute("UPDATE albums SET facts = ? WHERE id = ?", (json.dumps({"rel": rel, **card}), aid))
        facts[str(folder)] = {"files": files(lengths)}
        review.refresh(conn, aid)
        return aid

    monkeypatch.setattr(id_task, "folder_facts", lambda folder: facts.get(folder, {}))
    return SimpleNamespace(conn=conn, add=add)


def run_task(conn, settings, route, args=None, task_id=None, token=""):
    tid = task_id or tasks.enqueue(conn, "identify", args or {})
    run = tasks.Run(conn, tasks.get(conn, tid), json.loads(tasks.get(conn, tid)["args"]), settings,
                    {"client": Fake(route, token)})  # fmt: skip
    return id_task.step(run), run


def card(conn, aid):
    row = conn.execute("SELECT * FROM albums WHERE id = ?", (aid,)).fetchone()
    return row, json.loads(row["verdict"])


def test_task_writes_verdict_candidates_and_an_auto_pick(cards, settings):
    aid = cards.add(f"{ARTIST}/{ALBUM_DIR}", LENGTHS)
    cards.conn.execute(
        "INSERT INTO candidates (album_id, source, release_id, rank, fields, evidence) VALUES (?, 'beets', 'r1991', 0,"
        ' \'{}\', \'{"scan_match": {"how": "catno"}}\')',
        (aid,),
    )
    cards.conn.execute("UPDATE albums SET verdict = ? WHERE id = ?", (json.dumps({"source": "collect", "x": 1}), aid))
    rels = {"rg1": [mb_release("r2004", "2004", [200, 181, 239]), mb_release("r1991", "1991", [200, 150, 240])]}
    res, run = run_task(cards.conn, settings, world(releases=rels))
    row, v = card(cards.conn, aid)
    # the scans' evidence from the earlier candidates: r1991 has a cat. no.
    # on the scans but not the track list's lengths, r2004 every length
    assert v["kind"] == "auto" and v["release"] == "r1991" and v["source"] == "artist-first", v["reason"]
    assert v["task_id"] == run.id and v["collect"] == {"source": "collect", "x": 1} and len(v["links"]) == 0
    assert res["auto"] == 1 and res["picks set"] == 1 and res["cards"] == 1
    cands = cards.conn.execute("SELECT * FROM candidates WHERE album_id = ? AND source = 'mb' ORDER BY rank",
                            (aid,)).fetchall()  # fmt: skip
    assert [c["release_id"] for c in cands] == ["r1991", "r2004"]
    assert json.loads(cands[0]["evidence"])["exact"] == ["barcode/cat. no. on the scans"]
    assert json.loads(cands[1]["fields"])["year"] == 2004
    assert cards.conn.execute("SELECT COUNT(*) FROM candidates WHERE source = 'beets'").fetchone()[0] == 1
    p = cards.conn.execute("SELECT * FROM picks WHERE album_id = ?", (aid,)).fetchone()
    assert (p["kind"], p["value"], p["auto"], p["who"]) == ("release", "r1991", 1, "identify")
    assert row["status"] == "picked" and row["version"] > 1


def test_a_persons_pick_is_never_replaced(cards, settings):
    aid = cards.add(f"{ARTIST}/{ALBUM_DIR}", LENGTHS)
    cards.conn.execute("INSERT INTO picks (album_id, kind, value, who, at) VALUES (?, 'release', 'mine', 'alice', ?)",
                    (aid, db.now()))  # fmt: skip
    review.refresh(cards.conn, aid)
    rels = {"rg1": [mb_release("r2004", "2004", [200, 181, 239])]}
    res, _ = run_task(cards.conn, settings, world(releases=rels), {"albums": [aid]})
    _, v = card(cards.conn, aid)
    assert v["kind"] == "auto" and res["picks set"] == 0
    p = cards.conn.execute("SELECT * FROM picks WHERE album_id = ?", (aid,)).fetchone()
    assert (p["value"], p["who"], p["auto"]) == ("mine", "alice", 0)


def test_a_restarted_task_redoes_nothing(cards, settings):
    a = cards.add(f"{ARTIST}/{ALBUM_DIR}", LENGTHS)
    b = cards.add("Другой/Альбом", [100, 100, 100])
    rels = {"rg1": [mb_release("r2004", "2004", [200, 181, 239])]}
    first, run = run_task(cards.conn, settings, world(releases=rels), {"albums": [a, b]})
    assert first["artists"] == 2
    again, run2 = run_task(cards.conn, settings, world(releases=rels), task_id=run.id)
    assert again["already done by this task"] == 2 and again["requests"] == 0
    assert card(cards.conn, b)[1]["task_id"] == run.id


def test_a_box_is_auto_picked_whole_or_not_at_all(cards, settings):
    box = f"{ARTIST}/Ночной Поезд"
    one = cards.add(f"{box}/CD 1", [200, 180, 240])
    two = cards.add(f"{box}/CD 2", [100, 110, 120])
    rels = {"rg1": [mb_release("box", "1991", [[200, 180, 240], [100, 110, 120]])]}
    res, _ = run_task(cards.conn, settings, world(releases=rels), {"albums": [one]})  # the sibling comes along
    assert res["auto"] == 2 and res["picks set"] == 2
    assert {card(cards.conn, x)[1]["release"] for x in (one, two)} == {"box"}

    other_box = f"{ARTIST}/Ночной Поезд (Live)"
    three = cards.add(f"{other_box}/CD 1", [200, 180, 240])
    four = cards.add(f"{other_box}/CD 2", [300, 300, 300])  # fits no disc
    res, _ = run_task(cards.conn, settings, world(releases=rels), {"albums": [three, four]})
    assert res["album"] == 2 and res["picks set"] == 0 and res["box: auto taken back"] == 1
    _, v = card(cards.conn, three)
    assert v["kind"] == "album" and v["box_pick"] == "box" and "whole set" in v["reason"]
    assert cards.conn.execute("SELECT COUNT(*) FROM picks WHERE album_id IN (?, ?)", (three, four)).fetchone()[0] == 0


def test_the_kind_is_registered_through_the_worker():
    from yamlo import worker  # noqa: F401

    assert "identify" in tasks.KINDS


# ---- the token and the cache


class Resp:
    def __init__(self, code, body):
        self.status_code, self.body = code, body

    def json(self):
        return self.body


def test_the_token_goes_to_discogs_only_and_never_into_the_cache(tmp_path):
    c = net.Client("t", cache_dir=tmp_path / "cache", discogs_token="SECRETVALUE", sleep=lambda s: None)
    sent = []
    c.session.get = lambda url, params=None, headers=None, timeout=None: sent.append(headers) or Resp(200, {"a": 1})
    c.get_json(f"{net.DISCOGS}/releases/1")
    net.musicbrainz(c, "release/x")
    assert sent[0] == {"Authorization": "Discogs token=SECRETVALUE"} and sent[1] is None
    stored = [p.read_text() for p in (tmp_path / "cache").rglob("*.json")]
    assert len(stored) == 2 and not any("SECRETVALUE" in s for s in stored)
    assert "SECRETVALUE" not in repr(c)


def test_a_second_run_asks_nothing(tmp_path):
    c = net.Client("t", cache_dir=tmp_path / "cache", sleep=lambda s: None)
    answers = [Resp(200, {"releases": [1]}), Resp(404, {})]
    c.session.get = lambda url, params=None, headers=None, timeout=None: answers.pop(0)
    assert net.musicbrainz(c, "release", query="x") == {"releases": [1]}
    assert net.musicbrainz(c, "release", query="missing") == {}
    p = c.cache_path(f"{net.MUSICBRAINZ}/release", {"query": "x", "fmt": "json"})
    assert p.parent.name == p.stem[:2] and json.loads(p.read_text()) == {"releases": [1]}
    again = net.Client("t", cache_dir=tmp_path / "cache", sleep=lambda s: None)
    again.session.get = None  # any request would fail
    assert net.musicbrainz(again, "release", query="x") == {"releases": [1]}
    assert net.musicbrainz(again, "release", query="missing") == {}
    assert again.requests == 0 and again.cached == 2


def test_a_401_is_not_cached_and_names_its_status(tmp_path):
    c = net.Client("t", cache_dir=tmp_path / "cache", sleep=lambda s: None)
    c.session.get = lambda url, params=None, headers=None, timeout=None: Resp(401, {})
    with pytest.raises(net.NetError) as e:
        c.get_json(f"{net.DISCOGS}/releases/1")
    assert e.value.status == 401 and not list((tmp_path / "cache").rglob("*.json"))


def test_the_token_setting(monkeypatch):
    monkeypatch.setenv("YAMLO_DISCOGS_TOKEN", " SECRETVALUE ")
    s = load()
    assert s.discogs_token == "SECRETVALUE" and "SECRETVALUE" not in repr(s)
    assert id_task.client_for(s).discogs_token == "SECRETVALUE"


def test_the_cache_goes_where_the_settings_say(tmp_path):
    from yamlo.identify.task import client_for
    from yamlo.settings import Settings

    base = dict(data_dir=tmp_path / "data", beets_library=None, music_root=None, host="h", port=0,
                worker_stale_seconds=1, worker_poll_seconds=1)  # fmt: skip
    assert client_for(Settings(**base)).cache_dir == str(tmp_path / "data" / "http-cache")
    assert client_for(Settings(**base, http_cache_dir=tmp_path / "big")).cache_dir == str(tmp_path / "big")
