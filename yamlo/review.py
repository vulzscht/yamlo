"""The review: a card per album folder the tagger did not take, the releases
it may be (candidates, with their evidence), the pick a person (or the
identification stage) made for it, and what each import of it did.

A card's id is md5(folder)[:16], the id an earlier review tool gave the same
folder, so a card keeps its id across the move into yamlo.

A card's status follows from its pick and its latest result:
- a final result decides: imported, problems, double, gone;
- after a failed, not-taken or undone result, a newer pick makes it
  `picked` again, otherwise it is `failed`, `failed` or `waiting`;
- otherwise the pick decides (`picked`, or `skipped` for "none of these");
- otherwise `gone` when the folder is not there any more, else `waiting`.

`import_review` takes in an earlier tool's state: `review.json` (cards and
their beets candidates), `picks-done.tsv` (every import's result),
`picks.tsv` (picks not imported yet) and the review page's picks, as JSON
documents in a folder. Each source row is kept as it was.
"""

import csv
import glob
import hashlib
import json
import os
import re
from collections import Counter
from datetime import UTC, datetime
from urllib.parse import urlsplit

from . import db, tasks

FINAL = ("imported", "problems", "double", "gone")
# a card in one of these keeps its pick: undo it first
DONE = ("imported", "problems", "double")
RETRY = {"failed": "failed", "not-taken": "failed", "undone": "waiting"}
# a candidate's evidence, as the earlier tool marked it, apart from its fields
EVIDENCE_KEYS = ("name_match", "scan_match", "name_fit", "found_by", "in_library")


def album_id(folder: str) -> str:
    return hashlib.md5(folder.encode()).hexdigest()[:16]


def when(v) -> datetime | None:
    """A time as the sources write it: ISO 8601 with or without a zone
    (taken as UTC without), or milliseconds since the epoch."""
    if v in (None, ""):
        return None
    if isinstance(v, int | float):
        return datetime.fromtimestamp(v / 1000 if v > 1e11 else v, UTC)
    try:
        t = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def status_of(conn, aid: str, folder: str) -> str:
    res = conn.execute("SELECT status, at FROM results WHERE album_id = ? ORDER BY id DESC LIMIT 1", (aid,)).fetchone()
    pick = conn.execute("SELECT kind, at FROM picks WHERE album_id = ?", (aid,)).fetchone()
    picked = ("skipped" if pick["kind"] == "skip" else "picked") if pick else None
    if res is not None:
        if res["status"] in FINAL:
            return res["status"]
        newer = pick is not None and (when(pick["at"]) or datetime.min.replace(tzinfo=UTC)) > (
            when(res["at"]) or datetime.min.replace(tzinfo=UTC)
        )
        if newer:
            return picked
        return RETRY.get(res["status"], res["status"])
    if picked:
        return picked
    return "waiting" if os.path.isdir(folder) else "gone"


def refresh(conn, aid: str) -> str:
    """Recompute a card's status; bump its version when it changed."""
    row = conn.execute("SELECT folder, status FROM albums WHERE id = ?", (aid,)).fetchone()
    st = status_of(conn, aid, row["folder"])
    if st != row["status"]:
        conn.execute("UPDATE albums SET status = ?, version = version + 1, updated = ? WHERE id = ?",
                     (st, db.now(), aid))  # fmt: skip
    return st


def ensure_album(conn, folder: str, **fields) -> str:
    """A card for the folder (created bare when no source described it)."""
    aid = album_id(folder)
    conn.execute(
        """INSERT INTO albums (id, folder, rel, artist_folder, name, updated) VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT (id) DO NOTHING""",
        (aid, folder, fields.get("rel", ""), fields.get("artist_folder", ""),
         fields.get("name", os.path.basename(folder)), db.now()),
    )  # fmt: skip
    return aid


# --- the earlier tool's state ----------------------------------------------------


def _read_tsv(path: str) -> list[list[str]]:
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as fh:
        return [r for r in csv.reader(fh, delimiter="\t") if r]


def read_page_picks(folder: str) -> list[dict]:
    """The review page's picks: one JSON document per file, the pick itself
    or wrapped in {"data": ...} (as a listing of the page's database writes
    them)."""
    out = []
    for p in sorted(glob.glob(os.path.join(glob.escape(folder), "**", "*.json"), recursive=True)):
        with open(p, encoding="utf-8") as fh:
            d = json.load(fh)
        d = d.get("data", d) if isinstance(d, dict) else {}
        if isinstance(d, dict) and d.get("folder"):
            out.append(d)
    return out


def pick_of(doc: dict) -> tuple[str, str] | None:
    """(kind, value) of a page pick; None for what is not a card's pick (a
    doubles decision waits for the doubles page)."""
    kind, value = doc.get("kind"), str(doc.get("mbid") or "")
    if kind == "skip":
        return "skip", ""
    if kind != "release" or not value:
        return None
    if value.startswith("discogs:"):
        return "discogs", value.split(":", 1)[1]
    if value.startswith("manual:"):
        return "manual", value.split(":", 1)[1]
    if value.startswith(("http://", "https://")) and "bandcamp.com" in value:
        return "bandcamp", value
    return "release", value


def import_review(conn, work_dir: str, page_picks: str | None = None, apply: bool = False, who: str = "") -> dict:
    c: Counter = Counter()
    cards = []
    path = os.path.join(work_dir, "review.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            cards = json.load(fh)
    done = _read_tsv(os.path.join(work_dir, "picks-done.tsv"))
    done = [r for r in done if len(r) > 3 and r[0] != "time"]
    pending = [r for r in _read_tsv(os.path.join(work_dir, "picks.tsv")) if len(r) > 1 and r[0].startswith("/")]
    page = read_page_picks(page_picks) if page_picks else []
    c["cards in review.json"] = len(cards)
    c["results in picks-done.tsv"] = len(done)
    c["pending picks in picks.tsv"] = len(pending)
    c["page picks read"] = len(page)
    if not apply:
        folders = {x["folder"] for x in cards} | {r[1] for r in done} | {r[0] for r in pending}
        folders |= {d["folder"] for d in page if pick_of(d)}
        c["cards in all"] = len(folders)
        c["page picks that are not a card's (doubles decisions)"] = sum(1 for d in page if not pick_of(d))
        return dict(sorted(c.items()))
    conn.execute("BEGIN IMMEDIATE")
    try:
        for card in cards:
            aid = ensure_album(conn, card["folder"], rel=card.get("rel", ""),
                               artist_folder=card.get("artist_folder", ""), name=card.get("name", ""))  # fmt: skip
            facts = {k: v for k, v in card.items() if k not in ("candidates", "auto_pick", "recommendation")}
            verdict = {"source": "collect", "auto_pick": card.get("auto_pick"),
                       "recommendation": card.get("recommendation")}  # fmt: skip
            new = (json.dumps(facts, ensure_ascii=False), json.dumps(verdict, ensure_ascii=False))
            old = conn.execute("SELECT facts, verdict FROM albums WHERE id = ?", (aid,)).fetchone()
            if (old["facts"], old["verdict"]) != new:
                conn.execute(
                    "UPDATE albums SET facts = ?, verdict = ?, rel = ?, artist_folder = ?, name = ?,"
                    " version = version + 1, updated = ? WHERE id = ?",
                    (*new, card.get("rel", ""), card.get("artist_folder", ""), card.get("name", ""), db.now(), aid),
                )
            conn.execute("DELETE FROM candidates WHERE album_id = ? AND source = 'beets'", (aid,))
            for rank, cand in enumerate(card.get("candidates") or []):
                if not cand.get("mbid"):
                    continue
                conn.execute(
                    "INSERT OR REPLACE INTO candidates (album_id, source, release_id, rank, fields, evidence)"
                    " VALUES (?, 'beets', ?, ?, ?, ?)",
                    (aid, cand["mbid"], rank,
                     json.dumps({k: v for k, v in cand.items() if k not in EVIDENCE_KEYS}, ensure_ascii=False),
                     json.dumps({k: cand[k] for k in EVIDENCE_KEYS if cand.get(k)}, ensure_ascii=False)),
                )  # fmt: skip
                c["candidates"] += 1
        # results: every row, in order; imported again from scratch
        touched = {album_id(r[1]) for r in done}
        for aid in touched:
            conn.execute("DELETE FROM results WHERE album_id = ? AND task_id IS NULL", (aid,))
        for r in done:
            aid = ensure_album(conn, r[1])
            files = int(r[4]) if len(r) > 4 and r[4].isdigit() else None
            conn.execute(
                "INSERT INTO results (album_id, status, value, files, detail, at) VALUES (?, ?, ?, ?, ?, ?)",
                (aid, r[3], r[2], files, r[5] if len(r) > 5 else "", r[0]),
            )
        # picks: the page's first (it holds what the user decided, with a
        # time), then picks.tsv for folders the page has no pick for
        for d in page:
            p = pick_of(d)
            if p is None:
                c["page picks that are not a card's (doubles decisions)"] += 1
                continue
            aid = ensure_album(conn, d["folder"])
            at = when(d.get("at"))
            conn.execute(
                """INSERT OR REPLACE INTO picks (album_id, kind, value, auto, summary, who, at)
                   VALUES (?, ?, ?, ?, ?, 'review page', ?)""",
                (aid, p[0], p[1], 1 if d.get("auto") else 0, str(d.get("summary") or ""),
                 (at or datetime.now(UTC)).isoformat(timespec="seconds")),
            )  # fmt: skip
            c[f"picks from the page: {p[0]}"] += 1
        for folder, value in ((r[0], r[1]) for r in pending):
            aid = ensure_album(conn, folder)
            p = pick_of({"kind": "release", "mbid": value}) or ("release", value)
            cur = conn.execute(
                "INSERT OR IGNORE INTO picks (album_id, kind, value, who, at) VALUES (?, ?, ?, 'picks.tsv', ?)",
                (aid, p[0], p[1], db.now()),
            )
            c["picks from picks.tsv"] += cur.rowcount
        for (aid,) in conn.execute("SELECT id FROM albums").fetchall():
            c[f"status {refresh(conn, aid)}"] += 1
        c["cards in all"] = conn.execute("SELECT COUNT(*) FROM albums").fetchone()[0]
        tasks.event(conn, "review imported", who, counts=dict(c))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return dict(sorted(c.items()))


# --- a person's pick ---------------------------------------------------------------------------------


class Refused(Exception):  # noqa: N818 -- an answer, not an error
    """A request a rule refuses: the rule's name, why, the HTTP status, and
    anything the caller needs to go on (the current version)."""

    def __init__(self, rule: str, detail: str, status: int = 409, **extra):
        super().__init__(detail)
        self.rule, self.detail, self.status, self.extra = rule, detail, status, extra


UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
LINKS = "a MusicBrainz release (URL or id), a Discogs release (URL or discogs:<id>) or a Bandcamp album URL"


def parse_link(text: str) -> tuple[str, str]:
    """(kind, value) of a pasted link: a MusicBrainz release URL or bare id,
    `discogs.com/.../release/N` or `discogs:N`, a `*.bandcamp.com/album/...`
    URL. Anything else is refused with the reason."""
    t = (text or "").strip()
    if not t:
        raise Refused("bad-link", "no link given", 422)
    m = re.fullmatch(r"discogs:\s*(\d+)", t, re.I)
    if m:
        return "discogs", m.group(1)
    if UUID.fullmatch(t):
        return "release", t.lower()
    u = urlsplit(t if "://" in t else "https://" + t)
    host = (u.hostname or "").lower()
    if u.scheme not in ("http", "https") or not host:
        raise Refused("bad-link", f"not a link: expected {LINKS}", 422)

    def on(site: str) -> bool:
        return host == site or host.endswith("." + site)

    if on("musicbrainz.org"):
        m = re.match(r"/release/([0-9a-fA-F-]{36})(?:/|$)", u.path)
        if m and UUID.fullmatch(m.group(1)):
            return "release", m.group(1).lower()
        if u.path.startswith("/release-group/"):
            raise Refused("bad-link", "a MusicBrainz release group: open it and pick one of its releases", 422)
        raise Refused("bad-link", "a MusicBrainz link, but not to a release", 422)
    if on("discogs.com"):
        m = re.search(r"/release/(\d+)(?:[-/]|$)", u.path)
        if m:
            return "discogs", m.group(1)
        if "/master/" in u.path:
            raise Refused("bad-link", "a Discogs master: open it and pick one of its releases", 422)
        raise Refused("bad-link", "a Discogs link, but not to a release", 422)
    if host.endswith(".bandcamp.com"):
        if re.match(r"/album/[^/]+/?$", u.path):
            return "bandcamp", f"https://{host}{u.path.rstrip('/')}"
        raise Refused("bad-link", "a Bandcamp link, but not to an album (/album/...)", 422)
    raise Refused("bad-link", f"{host} is none of the sites a pick comes from: expected {LINKS}", 422)


def manual_details(value) -> dict:
    """A manual pick's details, checked: artist, album, tracks [{title,
    seconds?, artist?}] in file order; date, label, catno, country, media,
    comment optional."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            raise Refused("bad-manual", "the details are not JSON", 422) from None
    if not isinstance(value, dict):
        raise Refused("bad-manual", "the details are not an object", 422)
    for k in ("artist", "album"):
        if not isinstance(value.get(k), str) or not value[k].strip():
            raise Refused("bad-manual", f"{k} is missing", 422)
    for k in ("date", "label", "catno", "country", "media", "comment"):
        if value.get(k) is not None and not isinstance(value[k], str):
            raise Refused("bad-manual", f"{k} is not text", 422)
    if value.get("date") and not re.fullmatch(r"\d{4}(-\d{2}(-\d{2})?)?", value["date"].strip()):
        raise Refused("bad-manual", "date is not YYYY, YYYY-MM or YYYY-MM-DD", 422)
    tracks = value.get("tracks")
    if not isinstance(tracks, list) or not tracks:
        raise Refused("bad-manual", "tracks is not a list of tracks", 422)
    for n, t in enumerate(tracks, 1):
        if not isinstance(t, dict) or not isinstance(t.get("title"), str) or not t["title"].strip():
            raise Refused("bad-manual", f"track {n} has no title", 422)
        s = t.get("seconds")
        if s is not None and (isinstance(s, bool) or not isinstance(s, int | float) or s < 0):
            raise Refused("bad-manual", f"track {n}: seconds is not a length", 422)
        if t.get("artist") is not None and not isinstance(t["artist"], str):
            raise Refused("bad-manual", f"track {n}: artist is not text", 422)
    return value


def pick_value(kind: str | None, value=None, link: str | None = None) -> tuple[str, str]:
    """(kind, value) as stored, from a pick request: a link, or a kind and
    its value, checked."""
    if link is not None:
        return parse_link(link)
    if kind == "skip":
        return "skip", ""
    if kind == "manual":
        return "manual", json.dumps(manual_details(value), ensure_ascii=False)
    if kind not in ("release", "discogs", "bandcamp"):
        raise Refused("bad-pick", "kind is none of release, discogs, bandcamp, manual, skip (or send a link)", 422)
    if not isinstance(value, str) or not value.strip():
        raise Refused("bad-pick", f"a {kind} pick needs a value", 422)
    v = value.strip()
    if kind == "discogs" and v.isdigit():
        return "discogs", v
    got = parse_link(v)
    if got[0] != kind:
        raise Refused("bad-link", f"a {kind} pick, but the value is a {got[0]} link", 422)
    return got


def _card_for_write(conn, aid: str, version: int | None):
    row = conn.execute("SELECT id, status, version, artist_folder FROM albums WHERE id = ?", (aid,)).fetchone()
    if row is None:
        raise Refused("no-such-card", f"no card {aid}", 404)
    if version is not None and row["version"] != version:
        raise Refused("version-changed", f"the card changed: version {row['version']}, not {version}",
                      version=row["version"])  # fmt: skip
    if row["status"] in DONE:
        raise Refused("done-already", f"the card is {row['status']}: undo it first")
    return row


def set_pick(conn, aid: str, version: int | None, kind: str, value: str, summary: str = "", who: str = "") -> dict:
    """A person's pick on the card (replacing any pick, an auto one too):
    the version bumped, the status recomputed, an event."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = _card_for_write(conn, aid, version)
        conn.execute(
            "INSERT OR REPLACE INTO picks (album_id, kind, value, auto, summary, who, at) VALUES (?, ?, ?, 0, ?, ?, ?)",
            (aid, kind, value, summary, who, db.now()),
        )
        conn.execute("UPDATE albums SET version = version + 1, updated = ? WHERE id = ?", (db.now(), aid))
        st = refresh(conn, aid)
        tasks.event(conn, "pick", who, artist=row["artist_folder"], album=aid, kind=kind, value=value[:300])
        out = conn.execute("SELECT version FROM albums WHERE id = ?", (aid,)).fetchone()
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return {"album": aid, "status": st, "version": out["version"], "pick": {"kind": kind, "value": value}}


def clear_pick(conn, aid: str, version: int | None, who: str = "") -> dict:
    """The card's pick taken away (a pick, not data)."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = _card_for_write(conn, aid, version)
        old = conn.execute("SELECT kind, value FROM picks WHERE album_id = ?", (aid,)).fetchone()
        if old is None:
            raise Refused("not-picked", "the card has no pick")
        conn.execute("DELETE FROM picks WHERE album_id = ?", (aid,))
        conn.execute("UPDATE albums SET version = version + 1, updated = ? WHERE id = ?", (db.now(), aid))
        st = refresh(conn, aid)
        tasks.event(conn, "pick cleared", who, artist=row["artist_folder"], album=aid, kind=old["kind"],
                    value=old["value"][:300])  # fmt: skip
        out = conn.execute("SELECT version FROM albums WHERE id = ?", (aid,)).fetchone()
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return {"album": aid, "status": st, "version": out["version"], "pick": None}
