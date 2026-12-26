"""The `identify` task: artist-first identification of review cards, written
into the database.

Arguments, one of:
  {"albums": [card ids]}
  {"artist_folder": name}   that folder's cards, except imported, problems,
                            double and gone ones
  {"status": "waiting"}     cards with that status (the default)
A disc folder's sibling disc folders ("CD 1", "CD 2" under one parent) are
always decided with it: an auto-pick covers the whole set or none.

One step goes artist by artist. Each artist's cards are decided first (the
network), then written in one transaction:
- `albums.verdict`: {"kind" (auto | album | not-found | no-artist), "reason",
  "release" (auto only: a MusicBrainz release id or "discogs:<id>"),
  "source": "artist-first", "editions", "links", "artist", "artist_why",
  "album", "task_id", "at"}; an earlier tool's verdict is kept under
  "collect";
- the card's `mb` and `discogs` candidates, replaced (fields, evidence,
  rank);
- for an auto verdict, a pick (auto, who "identify"), only when the card has
  no pick and is waiting: a person's pick is never replaced. A folder the
  import left to a person (facts "held") never gets one.
The card's version is bumped and its status refreshed.

Resumable: a card whose verdict carries this task's id is not decided again,
so a restarted or resumed task goes on where it was. A stop request is
honoured between artists. A card decided while a question went unanswered
(a network failure) is not written; a later run decides it.
"""

import json
import logging
import os
from collections import Counter, defaultdict

from .. import db, review, tasks
from ..net import Client
from .artist_first import Web, box_rule, card_view, decide, disc_set, resolve_artist
from .facts import folder_facts

log = logging.getLogger("yamlo.identify")

SOURCE = "artist-first"
WHO = "identify"
# nobody waits for this task, and one unanswered question leaves a card
# undecided: a busy MusicBrainz is asked this many times
BUSY_ATTEMPTS = 20
CANDIDATES_KEPT = 50  # editions written as candidates, best first
NOT_AGAIN = ("imported", "problems", "double", "gone")


def client_for(settings, busy_attempts: int | None = None) -> Client:
    """The shared client, its answers cached in the cache dir (the data dir's
    http-cache unless the settings name another)."""
    cache = settings.http_cache_dir or os.path.join(str(settings.data_dir), "http-cache")
    return Client(settings.user_agent, cache_dir=str(cache), discogs_token=settings.discogs_token,
                  busy_attempts=busy_attempts)  # fmt: skip


def select(conn, args: dict) -> list:
    """The cards to identify, with their sibling disc folders."""
    if args.get("albums"):
        ids = [str(x) for x in args["albums"]]
        rows = conn.execute(f"SELECT * FROM albums WHERE id IN ({','.join('?' * len(ids))})", ids).fetchall()
    elif args.get("artist_folder"):
        rows = conn.execute(
            f"SELECT * FROM albums WHERE artist_folder = ? AND status NOT IN ({','.join('?' * len(NOT_AGAIN))})",
            (args["artist_folder"], *NOT_AGAIN),
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM albums WHERE status = ?", (args.get("status") or "waiting",)).fetchall()
    have = {r["id"] for r in rows}
    sets = {(r["artist_folder"], disc_set(r["folder"])) for r in rows if disc_set(r["folder"])}
    for artist, parent in sets:
        for r in conn.execute(
            f"SELECT * FROM albums WHERE artist_folder = ? AND status NOT IN ({','.join('?' * len(NOT_AGAIN))})",
            (artist, *NOT_AGAIN),
        ):
            if r["id"] not in have and disc_set(r["folder"]) == parent:
                rows.append(r)
                have.add(r["id"])
    return sorted(rows, key=lambda r: (r["artist_folder"], r["folder"]))


def card_of(conn, row) -> dict:
    """The card as the matcher reads it: the earlier tool's card (facts), the
    row's own names, and the beets candidates with their evidence."""
    card = json.loads(row["facts"] or "{}")
    card.update(folder=row["folder"], name=row["name"] or os.path.basename(row["folder"]),
                artist_folder=row["artist_folder"], rel=row["rel"] or card.get("rel") or row["folder"])  # fmt: skip
    card["candidates"] = [
        {"mbid": c["release_id"], **json.loads(c["evidence"] or "{}")}
        for c in conn.execute(
            "SELECT release_id, evidence FROM candidates WHERE album_id = ? AND source = 'beets' ORDER BY rank",
            (row["id"],),
        )
    ]
    # what the scans named when the artist was imported (cards.py)
    known = {c["mbid"] for c in card["candidates"]}
    card["candidates"] += [{"mbid": i, "scan_match": True} for i in card.pop("found", None) or [] if i not in known]
    return card


def done_here(row, task_id: int) -> dict | None:
    v = json.loads(row["verdict"] or "{}")
    return v if v.get("source") == SOURCE and v.get("task_id") == task_id else None


def _fields(r: dict, group: dict) -> dict:
    return {"title": r["title"], "year": r["year"], "country": r["country"], "format": r["format"],
            "labels": r["labels"], "catnos": sorted(r["catnos"]), "barcode": r["barcode"], "url": r["url"],
            "tracks": len(r["tracks"]), "album": group.get("title"), "album_id": group.get("id")}  # fmt: skip


def _evidence(e: dict) -> dict:
    return {"exact": e["exact"], "lens": e["lens"], "titles": e["titles"], "n": e["n"], "tracks": e["N"],
            "count_ok": e["count_ok"], "year_ok": e["year_ok"], "notes": e["notes"]}  # fmt: skip


def write(conn, aid: str, out: dict, task_id: int) -> bool:
    """One card's verdict, candidates and (maybe) pick; True when a pick was
    set. Inside the caller's transaction."""
    row = conn.execute("SELECT verdict, status, facts FROM albums WHERE id = ?", (aid,)).fetchone()
    old = json.loads(row["verdict"] or "{}")
    verdict = {"kind": out["verdict"], "reason": out["why"], "source": SOURCE, "editions": out["editions"],
               "links": out["links"], "artist": out["artist"], "artist_why": out["artist_why"],
               "album": out["album"], "task_id": task_id, "at": db.now()}  # fmt: skip
    if out["verdict"] == "auto":
        verdict["release"] = out["pick"]
    if out.get("box_pick"):
        verdict["box_pick"] = out["box_pick"]
    earlier = old if old.get("source") == "collect" else old.get("collect")
    if earlier:
        verdict["collect"] = earlier
    conn.execute("UPDATE albums SET verdict = ?, version = version + 1, updated = ? WHERE id = ?",
                 (json.dumps(verdict, ensure_ascii=False), db.now(), aid))  # fmt: skip
    conn.execute("DELETE FROM candidates WHERE album_id = ? AND source IN ('mb', 'discogs')", (aid,))
    seen, picked_rel = set(), None
    for e, g, r in out["scored"]:
        source, rid = ("discogs", r["id"].split(":", 1)[1]) if r["src"] == "dg" else ("mb", r["id"])
        if r["id"] == out["pick"]:
            picked_rel = (r, g)
        if (source, rid) in seen or len(seen) >= CANDIDATES_KEPT:
            continue
        conn.execute(
            "INSERT INTO candidates (album_id, source, release_id, rank, fields, evidence) VALUES (?, ?, ?, ?, ?, ?)",
            (aid, source, rid, len(seen), json.dumps(_fields(r, g), ensure_ascii=False),
             json.dumps(_evidence(e), ensure_ascii=False)),
        )  # fmt: skip
        seen.add((source, rid))
    pick_set = False
    if out["verdict"] == "auto" and row["status"] == "waiting" and not json.loads(row["facts"] or "{}").get("held"):
        has_pick = conn.execute("SELECT 1 FROM picks WHERE album_id = ?", (aid,)).fetchone()
        if has_pick is None:
            r = picked_rel[0] if picked_rel else {}
            if out["pick"].startswith("discogs:"):
                kind, value = "discogs", out["pick"].split(":", 1)[1]
            else:
                kind, value = "release", out["pick"]
            summary = " · ".join(str(r[k]) for k in ("title", "year", "country", "format") if r.get(k))
            conn.execute(
                "INSERT INTO picks (album_id, kind, value, auto, summary, who, at) VALUES (?, ?, ?, 1, ?, ?, ?)",
                (aid, kind, value, summary, WHO, db.now()),
            )
            pick_set = True
    review.refresh(conn, aid)
    return pick_set


def _heartbeat(conn, task_id: int) -> None:
    """A long step keeps its worker's heartbeat fresh, so that no other
    worker takes the task for abandoned."""
    conn.execute("UPDATE workers SET seen = ? WHERE name = (SELECT worker FROM tasks WHERE id = ?)",
                 (db.now(), task_id))  # fmt: skip


def identify_artist(web: Web, rows: list, conn, task_id: int, counts: Counter) -> dict[str, dict]:
    """Decisions for one artist's cards not yet done by this task: card id ->
    decision. Cards done by this task take part in the box rule only."""
    todo = [r for r in rows if done_here(r, task_id) is None]
    counts["already done by this task"] += len(rows) - len(todo)
    if not todo:
        return {}
    views = {r["id"]: card_view(card_of(conn, r), folder_facts(r["folder"])) for r in todo}
    names = Counter(a for v in views.values() for a in v["artists"])
    names = [n for n, _ in names.most_common(4)]
    folder_titles = list(dict.fromkeys(t for v in views.values() for t in v["titles"][:1]))
    before = web.failures
    try:
        art = resolve_artist(web, names, folder_titles)
    except Exception as e:  # noqa: BLE001  (the type only: a message could quote a request)
        counts[f"artist failed: {type(e).__name__}"] += 1
        return {}
    if web.failures > before:
        counts["left for a later run (no answer)"] += len(todo)
        return {}
    outs: dict[str, dict] = {}
    for r in todo:
        _heartbeat(conn, task_id)
        before = web.failures
        try:
            out = decide(web, views[r["id"]], art)
        except Exception as e:  # noqa: BLE001
            counts[f"card failed: {type(e).__name__}"] += 1
            continue
        if web.failures > before:
            counts["left for a later run (no answer)"] += 1
            continue
        outs[r["id"]] = out
    # the box rule sees every disc folder decided so far, these and earlier
    by_folder = {r["folder"]: outs[r["id"]] for r in todo if r["id"] in outs}
    for r in rows:
        v = done_here(r, task_id)
        if v is not None:
            by_folder[r["folder"]] = {"verdict": v["kind"], "pick": v.get("release"), "why": v["reason"]}
    for r in rows:
        if r["id"] not in outs and done_here(r, task_id) is None:
            # not decided (no answer): its set cannot be auto-picked now
            by_folder.setdefault(r["folder"], {"verdict": "undecided", "pick": None, "why": ""})
    counts["box: auto taken back"] += box_rule(by_folder)
    return outs


def step(run: tasks.Run) -> dict:
    conn = run.conn
    client = run.ctx.get("client") or client_for(run.settings, busy_attempts=BUSY_ATTEMPTS)
    web = Web(client, discogs=bool(getattr(client, "discogs_token", "")))
    rows = select(conn, run.args)
    by_artist: dict[str, list] = defaultdict(list)
    for r in rows:
        by_artist[r["artist_folder"]].append(r)
    counts: Counter = Counter()
    for i, (_, cards) in enumerate(sorted(by_artist.items())):
        outs = identify_artist(web, cards, conn, run.id, counts)
        conn.execute("BEGIN IMMEDIATE")
        try:
            for aid, out in outs.items():
                counts[out["verdict"]] += 1
                counts["picks set"] += write(conn, aid, out, run.id)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        counts["artists"] += 1
        _heartbeat(conn, run.id)
        log.info("identify: %d/%d artists, %s", i + 1, len(by_artist), dict(counts))
        stop = conn.execute("SELECT stop_requested FROM tasks WHERE id = ?", (run.id,)).fetchone()
        if i + 1 < len(by_artist) and stop is not None and stop["stop_requested"]:
            raise tasks.Stopped(f"stop requested after {i + 1} of {len(by_artist)} artists; resume goes on")
        if i + 1 < len(by_artist) and run.stopping():
            raise tasks.Interrupted()  # the next worker goes on after this artist
    counts.update(web.stats)
    counts["requests"] = getattr(client, "requests", 0)
    counts["from the cache"] = getattr(client, "cached", 0)
    return {"cards": len(rows), **dict(sorted(counts.items()))}


tasks.kind("identify", [("identify", step)])
