"""New and coming releases by the artists of the library.

ListenBrainz publishes one list of everything released lately or soon, with
MusicBrainz ids. A daily task fetches it and keeps what is by an artist who
has an album in the library. The list is the same for everybody: nothing
about the library is sent.

One row per release group (an album, whatever its editions). A row whose
group the library has is not shown; one that a person hid stays hidden; one
that was sent to the torrent client (torrents.py) says how far that is. An
artist's releases can be left out from then on ("not followed").

Limits: the list reaches 90 days back and ahead, so an album entered into
MusicBrainz later than that is missed, and so is an artist whose albums in
the library have no MusicBrainz id."""

import json
import re
from collections import Counter, defaultdict
from contextlib import closing
from datetime import UTC, date, datetime, timedelta

from . import bring, db, library, tasks
from .net import Client, NetError

KIND = "new-releases"
SCHEDULE_MINUTES = 24 * 60
LIST = "https://api.listenbrainz.org/1/explore/fresh-releases/"
DAYS = 90  # back and ahead: the most the list gives
KEPT_DAYS = 365  # an album neither got nor hidden is shown this long

NOT_FOLLOWED = "releases_not_followed"  # setting: {artist id: name}
CHECKED = "releases_checked"  # setting: when the list was last read

UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# MusicBrainz's names for nobody in particular
NOBODY = {
    "89ad4ac3-39f7-470e-963a-56509c546377",  # Various Artists
    "125ec42a-7229-4250-afc5-e057484327fe",  # [unknown]
    "eec63d3c-3b81-4ad4-b1e4-7c147d4d2b61",  # [no artist]
    "f731ccc4-e22a-43af-a747-64213329e088",  # [anonymous]
    "9be7f096-97ec-4615-8957-8d40b5dcbc41",  # [traditional]
    "314e1c25-dde7-4e4d-b2f4-0a7b9f7c56dc",  # [dialogue]
    "80a8851f-444c-4539-892b-ad2a49292aa9",  # [language instruction]
}

# what a release is, for the page's choice; the first ones are ticked
KINDS = [("album", "Albums", True), ("ep", "EPs", True), ("soundtrack", "Soundtracks", True), ("live", "Live", False),
         ("compilation", "Compilations", False), ("remix", "Remixes and mixes", False), ("single", "Singles", False),
         ("other", "Other", False)]  # fmt: skip

SCORE = re.compile(r"\W*\boriginal\b.*\b(sound\W?track|score)\b.*$|\W*オリジナル\W?サウンド\W?トラック.*$", re.I)


def kind_of(first: str, second: str) -> str:
    first, second = (first or "").lower(), (second or "").lower()
    if first == "single":
        return first
    k = {"dj-mix": "remix", "mixtape/street": "remix"}.get(second, second) or first
    return k if k in {k for k, _, _ in KINDS} else "other"


def configured(settings) -> bool:
    return bool(settings.beets_library and settings.beets_library.exists())


class Shelf:
    """What the library has, for holding the releases against it: its album
    artists by MusicBrainz id, its release groups, and its titles by artist
    (an album can have no MusicBrainz id, or its group another one)."""

    def __init__(self, settings):
        self.artists: dict[str, str] = {}
        self.groups: set[str] = set()
        self.titles: dict[tuple[str, str], int] = {}
        if not configured(settings):
            return
        names: dict[str, Counter] = defaultdict(Counter)
        with closing(library.connect_ro(library.db_path(settings))) as c:
            has = library.columns(c, "albums")
            col = [f if f in has else f"'' AS {f}" for f in ("mb_albumartistid", "mb_releasegroupid", "year")]
            for r in c.execute(f"SELECT albumartist, album, {', '.join(col)} FROM albums ORDER BY id"):
                ids = {i for i in UUID.findall(library.text(r["mb_albumartistid"]) or "")} - NOBODY
                self.groups.update(UUID.findall(library.text(r["mb_releasegroupid"]) or ""))
                for i in ids:
                    names[i][library.text(r["albumartist"]) or ""] += 1
                    key = (i, bring.title_key(library.text(r["album"]) or ""))
                    self.titles[key] = max(self.titles.get(key, 0), int(r["year"] or 0))
        # the name on most of the artist's albums; of two the shorter ("A", not "A & B")
        self.artists = {i: min(n, key=lambda x: (-n[x], len(x), x)) for i, n in names.items()}

    def has(self, row) -> bool:
        """The group itself, or an album of that name by that artist from that
        year on: an old one of the same name is another edition at most."""
        if row["group_id"] in self.groups:
            return True
        key, year = bring.title_key(row["title"]), int(row["date"][:4])
        return bool(key) and any(self.titles.get((i, key), 0) >= year - 1 for i in json.loads(row["artist_ids"]))


def not_followed(conn) -> dict[str, str]:
    return json.loads(tasks.setting(conn, NOT_FOLLOWED, "{}"))


def follow(conn, artist_id: str, name: str, on: bool, who: str = "") -> None:
    now = not_followed(conn)
    if on:
        now.pop(artist_id, None)
    else:
        now[artist_id] = name
    tasks.set_setting(conn, NOT_FOLLOWED, json.dumps(now, ensure_ascii=False), who)


def fetch(settings, client: Client | None = None) -> list[dict]:
    client = client or Client(settings.user_agent, intervals={}, timeout=120.0)
    j = client.get_json(LIST, params={"days": DAYS, "past": "true", "future": "true"})
    rows = (j.get("payload") or {}).get("releases") if isinstance(j, dict) else None
    if not rows:
        raise tasks.Stopped("ListenBrainz sent no releases")
    return rows


def _day(text) -> str:
    try:
        return date.fromisoformat(str(text)).isoformat()
    except ValueError:
        return ""


def keep(conn, rows: list[dict], artists: dict[str, str], run_id: int, today: date | None = None) -> dict:
    """The list's releases by these artists into the table. An album is there
    once, with its first date; one that the list no longer has (merged, or
    put off) goes again, unless a person did something with it."""
    groups: dict[str, dict] = {}
    for x in rows:
        g, day = x.get("release_group_mbid"), _day(x.get("release_date"))
        ids = [i for i in x.get("artist_mbids") or [] if i in artists and i not in NOBODY]
        if not g or not day or not ids or not x.get("release_name"):
            continue
        if g not in groups or day < groups[g]["date"]:
            groups[g] = {"date": day, "ids": ids, "x": x}
    new, t = 0, db.now()
    conn.execute("BEGIN IMMEDIATE")
    try:
        have = {r["group_id"] for r in conn.execute("SELECT group_id FROM new_releases")}
        for g, v in groups.items():
            x = v["x"]
            new += g not in have
            conn.execute(
                """INSERT INTO new_releases
                   (group_id, artist, artist_ids, credits, title, date, type, second, seen, updated)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (group_id) DO UPDATE SET artist = excluded.artist, artist_ids = excluded.artist_ids,
                   credits = excluded.credits, title = excluded.title, date = excluded.date, type = excluded.type,
                   second = excluded.second, seen = excluded.seen""",
                (g, x.get("artist_credit_name") or "", json.dumps(v["ids"]), len(x["artist_mbids"]),
                 x["release_name"], v["date"], x.get("release_group_primary_type") or "",
                 x.get("release_group_secondary_type") or "", run_id, t),
            )  # fmt: skip
        since = ((today or datetime.now(UTC).date()) - timedelta(days=DAYS - 1)).isoformat()
        gone = conn.execute("DELETE FROM new_releases WHERE state = '' AND seen <> ? AND date >= ?",
                            (run_id, since)).rowcount  # fmt: skip
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return {"listed": len(rows), "kept": len(groups), "new": new, "gone": gone}


def step_check(run: tasks.Run) -> dict:
    artists = Shelf(run.settings).artists
    if not artists:
        return {"artists": 0}  # no album has a MusicBrainz artist: nobody to ask for
    try:
        rows = fetch(run.settings)
    except NetError as e:
        raise tasks.Stopped(f"no list: {e}") from None
    done = keep(run.conn, rows, artists, run.id)
    tasks.set_setting(run.conn, CHECKED, db.now())
    return {"artists": len(artists), **done}


tasks.kind(KIND, [("check", step_check)])


def query_for(artist: str, title: str) -> str:
    """What to ask the indexers: the names as words, a soundtrack without
    "Original Motion Picture Soundtrack"."""
    words = re.sub(r"\(.*?\)|\[.*?\]", " ", title)
    words = SCORE.sub("", words) or words
    artist, words = (" ".join(re.sub(r"[^\w'’]+", " ", x).replace("_", " ").split()) for x in (artist, words))
    return words if f"{words} ".lower().startswith(f"{artist} ".lower()) else f"{artist} {words}"


def listing(conn, settings, today: date | None = None) -> dict:
    """The page's data. `coming`, `out`: releases neither in the library nor
    hidden, by date; `sent`: those at the torrent client; `hidden`."""
    today = today or datetime.now(UTC).date()
    shelf, off = Shelf(settings), not_followed(conn)
    out = {"coming": [], "out": [], "sent": [], "hidden": [], "in_library": 0}
    for r in conn.execute("SELECT * FROM new_releases ORDER BY date DESC, artist, title"):
        ids = json.loads(r["artist_ids"])
        mine = [i for i in ids if i not in off]
        if shelf.has(r):
            out["in_library"] += 1
            continue
        if r["state"] != "sent" and (not mine or r["date"] < (today - timedelta(days=KEPT_DAYS)).isoformat()):
            continue
        who = (mine or ids)[0]
        ours = shelf.artists.get(who) or r["artist"]
        name = r["artist"] if r["credits"] == 1 else ours  # alone, the credit is the artist's name
        # with others: the library's name when it is among theirs, else the first of them
        first = name if name.lower() in r["artist"].lower() else re.split(r"\s*[,;&]\s", r["artist"])[0]
        x = {"group": r["group_id"], "artist": r["artist"], "title": r["title"], "date": r["date"],
             "kind": kind_of(r["type"], r["second"]), "artist_id": who, "name": name,
             "library_artist": ours,
             "query": query_for(first, r["title"]), "torrent_name": r["torrent_name"]}  # fmt: skip
        where = r["state"] or ("coming" if r["date"] > today.isoformat() else "out")
        out[where].append(x)
    out["coming"].reverse()
    left_out = [{"id": i, "name": n} for i, n in sorted(off.items(), key=lambda t: t[1].lower())]
    return {**out, "artists": len(shelf.artists), "checked": tasks.setting(conn, CHECKED), "not_followed": left_out}
