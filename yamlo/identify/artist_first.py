"""Artist-first identification: which release a review card's folder is,
found through its artist instead of a search per folder.

A search per folder (artist, title, track count) returns the artist's other
albums when the database lacks this one, and they look like candidates.
This stage turns the search around:

  1. artist       the names of each artist folder (folder name, tags, rip-log
                  title lines) -> a MusicBrainz artist (and a Discogs artist,
                  with a token); spellings folded (case, ё/е, Cyrillic <->
                  Latin). A name several artists share goes to the one whose
                  discography covers most of the folder's album titles.
  2. discography  every release group (MusicBrainz) and master or release
                  (Discogs) of that artist.
  3. album        the card's title, edition notes stripped, fuzzy-matched
                  against the discography (albums, not releases).
  4. years        "[1990] Title (Reissue 2005)": 1990 checks the album, 2005
                  picks the edition.
  5. evidence     for the album's releases: the rip log's Disc ID, a barcode
                  (cue CATALOG; the scans, through the card's earlier
                  candidates), a catalogue number in the folder name, every
                  track's length within 3 s, track titles, and a gap-aware
                  track count ("9 of 10, missing 3"). A "CD 2" folder is
                  compared with disc 2 of the set.
  6. verdict      auto (one release wins, with the reason) | album (the
                  album is known, the edition is not: its editions, ranked)
                  | not-found (neither source has it: search links, no wrong
                  neighbours) | no-artist.

A tie nothing settles stays "album": a person picks among pressings.

The box rule (`box_rule`): an auto verdict for one disc folder of a set
("CD 1", "CD 2" under one parent) stands only when every disc folder of the
set is auto-picked on the same release; otherwise all of them are "album".
An auto-pick for one disc of a box would import that disc alone.
"""

import os
import re
import urllib.parse
from collections import Counter, defaultdict

from ..net import DISCOGS, Client, NetError, musicbrainz
from ..text import AUDIO_EXTS, ext_of
from .fold import alnum, norm, sim, split_title, year_of
from .stages import DISC_DIR

AUDIO_ORDER = re.compile(r"^\s*(\d{1,3})")
GENERIC = {"various artists", "various", "va", "сборник", "сборники", "разные исполнители", "v a"}
# a parent folder that groups albums rather than naming one
GROUPING = re.compile(r"discograph|дискограф|albums|альбомы|singles|lossless|flac|mp3|collection|коллекц", re.I)
EDITIONS_SHOWN = 8


class Web:
    """The questions this stage asks, on the shared client (rate limits,
    retries and the cache are the client's). MusicBrainz always; Discogs
    only with a token, and not again after a 401. A question without an
    answer returns {} and is counted in `failures`: a card decided on a
    missing answer is not written."""

    def __init__(self, client: Client, discogs: bool):
        self.client = client
        self.discogs = discogs
        self.failures = 0
        self.stats: Counter = Counter()

    def mb(self, path: str, **q) -> dict:
        try:
            return musicbrainz(self.client, path, **q) or {}
        except NetError:
            self.failures += 1
            self.stats["musicbrainz: no answer"] += 1
            return {}

    def dg(self, path: str, **q) -> dict:
        if not self.discogs:
            return {}
        try:
            return self.client.get_json(f"{DISCOGS}/{path}", params=q or None) or {}
        except NetError as e:
            if e.status == 401:
                self.discogs = False
                self.stats["discogs: 401, skipped from then on"] += 1
            else:
                self.failures += 1
                self.stats["discogs: no answer"] += 1
            return {}


# ---- the card


def clean_artist_folder(name: str) -> str:
    """An artist folder's name without a copy's suffix ("X.bak", "X (2)")."""
    return re.sub(r"(\.bak|\s*\((copy|\d+)\)|\s+copy)$", "", name, flags=re.I).strip()


def card_view(card: dict, facts: dict | None) -> dict:
    """Everything the matcher needs from one card: the card (folder, rel,
    name, artist_folder, tag_album, tag_artist, name_hints, files and its
    earlier candidates [{"mbid", "scan_match", "name_match"}]) and the
    folder's facts (`facts.folder_facts`), when read."""
    files = (facts or {}).get("files") or []
    name = card["name"]
    path_parts = (card.get("rel") or card["folder"]).split("/")
    album_dir = name
    if DISC_DIR.match(name) and len(path_parts) >= 2:
        album_dir = path_parts[-2]
    tags_album = Counter(f.get("album") for f in files if f.get("album"))
    tags_aa = Counter(f.get("albumartist") for f in files if f.get("albumartist"))
    tags_a = Counter(f.get("artist") for f in files if f.get("artist"))
    titles = []
    core, original, edition, noise = split_title(album_dir)
    titles.append(core)
    # a pressing's folder under its album's folder: the parent names the
    # album (not when the parent is the artist folder or a grouping folder)
    if album_dir != name and len(path_parts) >= 3:
        parent = path_parts[-3]
    else:
        parent = path_parts[-2] if len(path_parts) >= 2 else ""
    if parent and norm(parent) != norm(card["artist_folder"]) and not GROUPING.search(parent):
        pc, po, _, _ = split_title(parent)
        titles.append(pc)
        original = original or po
    for alb in [card.get("tag_album")] + [a for a, _ in tags_album.most_common(2)]:
        if alb:
            c, o, e, _ = split_title(alb)
            titles.append(c)
            original = original or o
            edition = edition or e
    log_artists = []
    for h in card.get("name_hints") or []:
        t = h.get("text") or ""
        m = re.search(r'^\s*TITLE\s+"(.+)"\s*$', t, re.M)
        if m:
            titles.append(split_title(m.group(1))[0])
        m = re.search(r'^\s*PERFORMER\s+"(.+)"\s*$', t, re.M)
        if m:
            log_artists.append(m.group(1))
        if (h.get("on") or "").startswith("rip log") and " / " in t:
            a, _, b = t.partition(" / ")
            log_artists.append(a.strip())
            titles.append(split_title(b.strip())[0])
    artists = [clean_artist_folder(card["artist_folder"])]
    # "Artist - Title": the artist's name in front of the title
    prefixed = []
    for t in titles:
        a, sep, rest = t.partition(" - ")
        if sep and rest and sim(a, artists[0]) >= 0.85:
            prefixed.append(rest.strip())
    titles = [t for t in dict.fromkeys(prefixed + titles) if t and norm(t)]
    more = [card.get("tag_artist")] + [a for a, _ in tags_aa.most_common(1)] + [a for a, _ in tags_a.most_common(1)]
    artists += [a for a in more + log_artists if a]
    artists = [a for a in dict.fromkeys(artists) if norm(a)]
    track_artists = {norm(f.get("artist") or "") for f in files if f.get("artist")}
    compilation = any(norm(a) in GENERIC for a in tags_aa) or (
        len(track_artists) > max(2, len(files) // 2) and not tags_aa
    )
    # tracks in order: disc (tag or sub-folder), then track number, then name
    tracks = []
    for f in files:
        dn = AUDIO_ORDER.match(str(f.get("dn") or ""))
        sub = os.path.dirname(f["p"])
        dsub = DISC_DIR.match(os.path.basename(sub)) if sub else None
        disc = int(dn.group(1)) if dn else (int(dsub.group(2)) if dsub and dsub.group(2).isdigit() else 1)
        tn = AUDIO_ORDER.match(str(f.get("tn") or "")) or AUDIO_ORDER.match(os.path.basename(f["p"]))
        title = f.get("title") or re.sub(r"^\d+[\s.\-_]*", "", os.path.splitext(os.path.basename(f["p"]))[0])
        tracks.append({"disc": disc, "tn": int(tn.group(1)) if tn else None, "len": f.get("len") or 0, "title": title})
    tracks.sort(key=lambda t: (t["disc"], t["tn"] if t["tn"] is not None else 999))
    n_files = len(tracks) or card.get("files") or 0
    barcodes = {b["barcode"] for b in (facts or {}).get("barcodes") or []}
    catnos = {alnum(n) for n in noise if re.search(r"[A-Za-z]{2,}\s?-?\s?\d{2,}", n)}
    catnos |= {alnum(m) for m in re.findall(r"\b[A-Z]{2,6}[- ]?\d{2,6}(?:[- ]\d{1,3})?\b", album_dir)}
    discids = {t["discid"] for t in (facts or {}).get("tocs") or []}
    old_evidence = {c["mbid"]: [k for k in ("scan_match", "name_match") if c.get(k)]
                    for c in card.get("candidates") or [] if c.get("mbid")}  # fmt: skip
    m = re.search(r"(?:^|[\s,._\[(-])(?:cd|disc|disk|диск)\s*[-_.]?\s*(\d{1,2})\s*[\])]?\s*$", name, re.I)
    return {"folder": card["folder"], "artist_folder": card["artist_folder"], "titles": titles, "artists": artists,
            "disc_no": int(m.group(1)) if m else None, "original": original, "edition": edition,
            "compilation": compilation, "tracks": tracks, "n": n_files, "barcodes": barcodes,
            "catnos": {c for c in catnos if len(c) >= 4}, "discids": discids, "old_evidence": old_evidence,
            "has_facts": bool(files)}  # fmt: skip


# ---- 1, 2: the artist and its discography


def mb_artist_candidates(web: Web, name: str) -> list[tuple]:
    """[(similarity, id, name, disambiguation)], best first, at most 6."""
    n = name.replace('"', "")
    d = web.mb("artist", query=f'artist:"{n}" OR alias:"{n}"', limit=10)
    out = []
    for a in d.get("artists") or []:
        names = [a.get("name"), a.get("sort-name")] + [x.get("name") for x in a.get("aliases") or []]
        s = max((sim(name, x) for x in names if x), default=0)
        if s >= 0.88 and int(a.get("score") or 0) >= 70:
            out.append((round(s, 2), int(a.get("score") or 0), a["id"], a.get("name"), a.get("disambiguation") or ""))
    out.sort(key=lambda x: (-x[0], -x[1]))
    return [(s, aid, nm, dis) for s, _, aid, nm, dis in out[:6]]


def mb_discography(web: Web, artist_id: str) -> list[dict]:
    rgs, off = [], 0
    while True:
        d = web.mb("release-group", artist=artist_id, limit=100, offset=off)
        if not d:
            break
        page = d.get("release-groups") or []
        rgs += [{"src": "mb", "id": g["id"], "title": g["title"], "year": year_of(g.get("first-release-date")),
                 "type": "/".join([g.get("primary-type") or ""] + (g.get("secondary-types") or []))}
                for g in page]  # fmt: skip
        off += len(page)
        if not page or off >= int(d.get("release-group-count") or 0) or off >= 1000:
            break
    return rgs


def dg_artist_candidates(web: Web, name: str) -> list[tuple]:
    d = web.dg("database/search", type="artist", q=name, per_page=10)
    out = []
    for a in d.get("results") or []:
        t = re.sub(r"\s*\(\d+\)$", "", a.get("title") or "")
        s = sim(name, t)
        if s >= 0.88:
            out.append((s, a["id"], t, ""))
    out.sort(reverse=True)
    return out[:4]


def dg_discography(web: Web, artist_id) -> list[dict]:
    out, page = [], 1
    while page <= 10:
        d = web.dg(f"artists/{artist_id}/releases", per_page=100, page=page, sort="year")
        if not d:
            break
        for r in d.get("releases") or []:
            if r.get("role", "Main") != "Main":
                continue
            out.append({"src": "dg", "id": f"{r.get('type')}:{r['id']}", "title": r.get("title") or "",
                        "year": r.get("year") or None, "type": r.get("format") or r.get("type") or ""})  # fmt: skip
        pages = (d.get("pagination") or {}).get("pages") or 1
        if page >= pages:
            break
        page += 1
    return out


def coverage(disco: list[dict], titles: list[str]) -> int:
    return sum(1 for t in titles if any(sim(t, g["title"]) >= 0.85 for g in disco))


def resolve_artist(web: Web, names: list[str], folder_titles: list[str]) -> dict:
    """-> {"mb": (id, name) | None, "dg": (id, name) | None, "disco": [...], "why": str}"""
    res: dict = {"mb": None, "dg": None, "disco": [], "why": ""}
    cands: list[tuple] = []
    for name in names[:4]:
        cands += [c for c in mb_artist_candidates(web, name) if c[1] not in {x[1] for x in cands}]
    if cands:
        best = None
        for rank, (s, aid, aname, _) in enumerate(cands[:6]):
            if best is not None and best[0][0] > 0 and rank >= 3:
                break
            disco = mb_discography(web, aid)
            key = (coverage(disco, folder_titles), s, -rank)
            if best is None or key > best[0]:
                best = (key, aid, aname, disco)
        res["mb"] = (best[1], best[2])
        res["disco"] += best[3]
        res["why"] = (
            f"MusicBrainz {best[2]} ({best[0][0]} of {len(folder_titles)} titles in its discography"
            + (f"; {len(cands)} artists by that name" if len(cands) > 1 else "")
            + ")"
        )
    if not web.discogs:
        web.stats["discogs: skipped (artists)"] += 1
        return res
    dc: list[tuple] = []
    for name in names[:3]:
        dc += [c for c in dg_artist_candidates(web, name) if c[1] not in {x[1] for x in dc}]
    if dc:
        best = None
        for s, aid, aname, _ in dc[:3]:
            disco = dg_discography(web, aid)
            key = (coverage(disco, folder_titles), s, len(disco))
            if best is None or key > best[0]:
                best = (key, aid, aname, disco)
        res["dg"] = (best[1], best[2])
        res["disco"] += best[3]
        res["why"] += ("; " if res["why"] else "") + f"Discogs {best[2]} ({best[0][0]} of {len(folder_titles)})"
    return res


# ---- 3, 4: the album


def match_albums(view: dict, disco: list[dict]) -> list[tuple]:
    """[(score adjusted by the year, title score, album)], best first,
    MusicBrainz before Discogs on equal scores; only titles from 0.6."""
    scored = []
    for g in disco:
        # the album's own title also without its "(Live)" / ": Live" tail
        live = re.sub(r"\s*[:\-–]\s*(live|концерт)\s*$", " (live)", g["title"], flags=re.I)
        gt = [g["title"], split_title(live)[0]]
        s = max((sim(t, x) for t in view["titles"] for x in gt if x), default=0)
        if s < 0.6:
            continue
        adj = s
        if view["original"] and g["year"]:
            adj += 0.03 if g["year"] == view["original"] else (-0.03 if abs(g["year"] - view["original"]) > 1 else 0)
        scored.append((round(adj, 3), round(s, 3), g))
    scored.sort(key=lambda x: (-x[0], x[2]["src"] != "mb"))
    return scored


# ---- 5: releases and their evidence


def mb_releases(web: Web, rg_id: str, pages: int = 4) -> list[dict]:
    raw, off = [], 0
    while True:
        q = {"release-group": rg_id, "inc": "media+recordings+labels+discids", "limit": 100}
        if off:
            q["offset"] = off
        d = web.mb("release", **q)
        page = d.get("releases") or []
        raw += page
        off += len(page)
        if not page or off >= int(d.get("release-count") or 0) or off >= 100 * pages:
            break
    out = []
    for r in raw:
        media = [m for m in r.get("media") or [] if (m.get("format") or "CD") not in ("DVD-Video", "DVD", "Blu-ray")]
        tracks = [{"disc": i + 1, "pos": t.get("position") or j + 1, "title": t.get("title") or "",
                   "len": (t.get("length") or 0) / 1000.0}
                  for i, m in enumerate(media) for j, t in enumerate(m.get("tracks") or [])]  # fmt: skip
        labels = r.get("label-info") or []
        out.append({"src": "mb", "id": r["id"], "title": r.get("title"), "year": year_of(r.get("date")),
                    "country": r.get("country"), "barcode": r.get("barcode") or "",
                    "catnos": {alnum(li.get("catalog-number")) for li in labels if li.get("catalog-number")},
                    "labels": [((li.get("label") or {}).get("name") or "") for li in labels],
                    "format": "+".join(sorted({m.get("format") or "?" for m in media})),
                    "discids": {x["id"] for m in media for x in m.get("discs") or []},
                    "tracks": tracks, "url": f"https://musicbrainz.org/release/{r['id']}"})  # fmt: skip
    return out


def dur(s: str | None) -> int:
    """Seconds of "m:ss" or "h:mm:ss"; 0 for anything else."""
    m = re.match(r"^(\d+):(\d{2})(?::(\d{2}))?$", (s or "").strip())
    if not m:
        return 0
    a, b, c = m.groups()
    return int(a) * 3600 + int(b) * 60 + int(c) if c else int(a) * 60 + int(b)


def dg_release_detail(web: Web, rid) -> dict | None:
    r = web.dg(f"releases/{rid}")
    if not r:
        return None
    tracks, disc = [], 1
    for t in r.get("tracklist") or []:
        if t.get("type_") not in (None, "track"):
            continue
        m = re.match(r"^(?:CD)?(\d+)[-.](\d+)$", t.get("position") or "")
        if m:
            disc = int(m.group(1))
        title, length = t.get("title") or "", dur(t.get("duration"))
        tracks.append({"disc": disc, "pos": len(tracks) + 1, "title": title, "len": length})
    ids = r.get("identifiers") or []
    labels = r.get("labels") or []
    return {"src": "dg", "id": f"discogs:{rid}", "title": r.get("title"),
            "year": year_of(r.get("released") or r.get("year")), "country": r.get("country"),
            "barcode": next((alnum(i.get("value")) for i in ids if i.get("type") == "Barcode"), ""),
            "catnos": {alnum(li.get("catno")) for li in labels if li.get("catno") and li.get("catno") != "none"},
            "labels": [li.get("name") or "" for li in labels],
            "format": "+".join(sorted({f.get("name") or "?" for f in r.get("formats") or []})),
            "discids": set(), "tracks": tracks,
            "url": r.get("uri") or f"https://www.discogs.com/release/{rid}"}  # fmt: skip


def dg_releases(web: Web, gid: str, view: dict, cap: int = 6) -> list[dict]:
    """The releases of a Discogs master (at most `cap`: the edition year
    first, then CDs) or the one release."""
    kind, _, num = gid.partition(":")
    if kind == "release":
        r = dg_release_detail(web, num)
        return [r] if r else []
    vers = web.dg(f"masters/{num}/versions", per_page=100).get("versions") or []

    def key(v):
        y = year_of(v.get("released"))
        return (0 if view["edition"] and y == view["edition"] else 1, 0 if "CD" in (v.get("format") or "") else 1,
                y or 9999)  # fmt: skip

    out = []
    for v in sorted(vers, key=key)[:cap]:
        r = dg_release_detail(web, v["id"])
        if r:
            out.append(r)
    return out


def evidence(view: dict, rel: dict) -> dict:
    """What ties the folder to one release: exact evidence (Disc ID,
    barcode, catalogue number, the scans), how many track lengths (within
    3 s) and titles agree, whether the track count fits (gaps named), and
    whether the release's year is the edition's."""
    ev = []
    if rel["src"] == "mb" and view["discids"] & rel["discids"]:
        ev.append("disc id")
    bc = alnum(rel["barcode"]).lstrip("0")
    if bc and any(alnum(b).lstrip("0") == bc for b in view["barcodes"]):
        ev.append("barcode (cue)")
    if rel["catnos"] & view["catnos"]:
        ev.append("cat. no. (folder name)")
    for k in view["old_evidence"].get(rel["id"], []):
        ev.append({"scan_match": "barcode/cat. no. on the scans", "name_match": "cat. no. in the names"}[k])
    files, rt = view["tracks"], rel["tracks"]
    if view["disc_no"] and len({t["disc"] for t in rt}) >= view["disc_no"] > 0:
        # a "CD 2" folder against disc 2 of the set
        rt = [dict(t, disc=1) for t in rt if t["disc"] == view["disc_no"]]
        files = [dict(t, disc=1) for t in files]
    n, total = view["n"], len(rt)
    lens = titles = 0
    missing: list[int] = []
    if files:
        tns = [t["tn"] for t in files]
        discs = {t["disc"] for t in files}
        if all(tns) and len({(t["disc"], t["tn"]) for t in files}) == len(files):
            by_pos = {(t["disc"], t["tn"]): t for t in files}
            rel_disc = defaultdict(list)
            for r in rt:
                rel_disc[r["disc"]].append(r)
            single = len(discs) == 1 and len(rel_disc) == 1
            pairs = []
            for (d, tn), t in by_pos.items():
                lst = rel_disc.get(1 if single else d) or []
                if 1 <= tn <= len(lst):
                    pairs.append((t, lst[tn - 1]))
            if single:
                have = {tn for (_, tn) in by_pos}
                missing = [i for i in range(1, total + 1) if i not in have] if max(have) <= total else []
        else:
            pairs = list(zip(files, rt, strict=False))
        for t, r in pairs:
            if r["len"] and t["len"] and abs(r["len"] - t["len"]) <= 3:
                lens += 1
            if sim(t["title"], r["title"]) >= 0.8:
                titles += 1
    if n == total:
        notes = [f"{n} tracks"]
    elif missing and n + len(missing) == total:
        notes = [f"{n} of {total}, missing {', '.join(map(str, missing))}"]
    else:
        notes = [f"{n} files, {total} tracks"]
    count_ok = n == total or bool(missing and n + len(missing) == total)
    year_ok = bool(view["edition"] and rel["year"] == view["edition"])
    return {"exact": ev, "lens": lens, "titles": titles, "count_ok": count_ok, "year_ok": year_ok,
            "notes": notes, "n": n, "N": total}  # fmt: skip


def rank_key(e: dict, n: int) -> tuple:
    return (
        len(e["exact"]) > 0,
        e["count_ok"],
        (e["lens"] / n) if n else 0,
        (e["titles"] / n) if n else 0,
        e["year_ok"],
    )


# ---- 6: the verdict


def search_links(view: dict) -> list[dict]:
    """A MusicBrainz and a Discogs search for artist and title."""
    artist = view["artists"][0] if view["artists"] else ""
    q = f"{artist} {view['titles'][0] if view['titles'] else ''}".strip()
    q = urllib.parse.quote(q)
    return [{"name": "MusicBrainz", "url": f"https://musicbrainz.org/search?type=release&query={q}"},
            {"name": "Discogs", "url": f"https://www.discogs.com/search/?type=all&q={q}"}]  # fmt: skip


def decide(web: Web, view: dict, art: dict | None) -> dict:
    """One card's verdict: {"folder", "artist", "artist_why", "verdict", "album",
    "pick", "why", "editions", "links", "scored"}."""
    found_artist = art and (art["mb"] or art["dg"])
    out = {"folder": view["folder"], "artist": found_artist[1] if found_artist else None,
           "artist_why": art["why"] if art else "", "verdict": None, "album": None, "pick": None, "why": "",
           "editions": [], "links": [], "scored": []}  # fmt: skip
    if not found_artist:
        out["verdict"] = "no-artist"
        out["links"] = search_links(view)
        out["why"] = "no artist of that name" + (" (compilation)" if view["compilation"] else "")
        return out
    albums = [a for a in match_albums(view, art["disco"]) if a[0] >= 0.85]
    if not albums and art["mb"]:
        # a release titled otherwise than its group (a translated title):
        # releases by title, limited to this artist
        extra = []
        for t in view["titles"][:2]:
            tq = t.replace('"', "")
            d = web.mb("release", query=f'release:"{tq}" AND arid:{art["mb"][0]}', limit=10)
            for r in d.get("releases") or []:
                g = r.get("release-group") or {}
                if g.get("id") and sim(t, r.get("title") or "") >= 0.85:
                    extra.append({"src": "mb", "id": g["id"], "title": r.get("title"),
                                  "year": year_of(r.get("date")), "type": g.get("primary-type") or ""})  # fmt: skip
        albums = [a for a in match_albums(view, extra) if a[0] >= 0.85]
    if not albums:
        found = {}
        for t in view["titles"][:2]:
            for a in view["artists"][:2]:
                tq, aq = t.replace('"', ""), a.replace('"', "")
                q = f'release:"{tq}" AND artist:"{aq}"'
                for r in web.mb("release", query=q, limit=10).get("releases") or []:
                    credit = " ".join((c.get("name") or "") for c in r.get("artist-credit") or [])
                    g = r.get("release-group") or {}
                    if g.get("id") and sim(t, r.get("title") or "") >= 0.85 and sim(a, credit) >= 0.85:
                        found[g["id"]] = {"src": "mb", "id": g["id"], "title": r.get("title"),
                                          "year": year_of(r.get("date")),
                                          "type": g.get("primary-type") or ""}  # fmt: skip
        albums = [a for a in match_albums(view, list(found.values())) if a[0] >= 0.85]
        if albums:
            out["artist_why"] += "; album found by a release search, not in that artist's discography"
    if not albums and view["discids"]:
        # the rip log's Disc ID names the album under another title or artist
        found = {}
        for did in sorted(view["discids"])[:2]:
            for r in web.mb(f"discid/{did}", inc="release-groups").get("releases") or []:
                g = r.get("release-group") or {}
                if g.get("id"):
                    found[g["id"]] = {"src": "mb", "id": g["id"], "title": g.get("title") or r.get("title"),
                                      "year": year_of(g.get("first-release-date")),
                                      "type": g.get("primary-type") or ""}  # fmt: skip
        albums = [(1.0, 1.0, g) for g in found.values()][:3]
    if not albums:
        out["verdict"] = "not-found"
        out["links"] = search_links(view)
        weak = match_albums(view, art["disco"])[:1]
        out["why"] = "not in the discography" + (f" (closest: {weak[0][2]['title']}, {weak[0][1]:.2f})" if weak else "")
        return out

    def best_of(src: str, k: int) -> list[tuple]:
        lst = [a for a in albums if a[2]["src"] == src]
        return [a for a in lst if a[0] >= lst[0][0] - 0.02][:k] if lst else []

    mb_groups, dg_groups = best_of("mb", 3), best_of("dg", 2)
    groups = sorted(mb_groups + dg_groups, key=lambda a: (-a[0], a[2]["src"] != "mb"))
    top = groups[0][2]
    out["album"] = {"title": top["title"], "year": top["year"], "src": top["src"], "id": top["id"],
                    "score": groups[0][1],
                    "also": [f"{g['title']} ({g['src']})" for _, _, g in groups[1:]]}  # fmt: skip
    rels = [(g, r) for _, _, g in mb_groups for r in mb_releases(web, g["id"])]
    res = choose(out, view, rels)
    if res["verdict"] == "auto" or not dg_groups or not web.discogs:
        return res
    # Discogs only where MusicBrainz did not settle it
    rels += [(g, r) for _, _, g in dg_groups for r in dg_releases(web, g["id"], view)]
    return choose(out, view, rels)


def choose(out: dict, view: dict, rels: list[tuple]) -> dict:
    """auto when one release wins on the evidence, else album (rule: a tie
    nothing settles is a person's pick)."""
    out = dict(out)
    if not rels:
        out["verdict"] = "album"
        out["why"] = "album known, its releases not loaded"
        return out
    n = view["n"]
    scored = sorted(((evidence(view, r), g, r) for g, r in rels), key=lambda x: rank_key(x[0], n), reverse=True)
    out["scored"] = scored
    out["editions"] = [{"id": r["id"], "src": r["src"], "title": r["title"], "year": r["year"], "country": r["country"],
                        "format": r["format"], "labels": r["labels"][:2], "catnos": sorted(r["catnos"])[:2],
                        "barcode": r["barcode"], "evidence": e["exact"], "lens": f"{e['lens']}/{n}",
                        "titles": f"{e['titles']}/{n}", "notes": e["notes"], "url": r["url"]}
                       for e, g, r in scored[:EDITIONS_SHOWN]]  # fmt: skip
    # exact evidence picks only when the folder is that release's track list
    # (10 files against a 49-track box set is another release of the album)
    exact = [x for x in scored if x[0]["exact"] and (x[0]["count_ok"] or (n and x[0]["lens"] >= 0.8 * n))]
    # lengths alone pick only from 3 tracks up: one or two matching lengths
    # say little (a promo single); those need exact evidence
    full = [x for x in scored if x[0]["count_ok"] and n >= 3 and x[0]["lens"] == n and view["has_facts"]]
    pick, why = None, ""
    if len(exact) == 1:
        pick, why = exact[0], "only release with " + ", ".join(exact[0][0]["exact"])
    elif len(exact) > 1:
        ex_full = [x for x in exact if any(x is y for y in full)]
        if len(ex_full) == 1:
            pick, why = ex_full[0], ", ".join(ex_full[0][0]["exact"]) + " and every track length"
    elif len(full) == 1:
        pick, why = full[0], "only release with every track length within 3 s"
    elif len(full) > 1 and view["edition"]:
        fy = [x for x in full if x[0]["year_ok"]]
        if len(fy) == 1:
            pick, why = fy[0], f"every track length, and the {view['edition']} edition the folder names"
    if pick:
        e, _, r = pick
        out["verdict"], out["pick"] = "auto", r["id"]
        out["why"] = f"{why} ({'; '.join(e['notes'])})"
    else:
        out["verdict"] = "album"
        out["why"] = (f"{len(rels)} editions" + (f", {len(full)} with every track length" if full else "")
                      + ("" if view["has_facts"] else "; no track lengths read"))  # fmt: skip
    return out


# ---- boxes


def _has_audio(folder: str) -> bool:
    for _, _, files in os.walk(folder):
        if any(ext_of(f) in AUDIO_EXTS for f in files):
            return True
    return False


def disc_set(folder: str) -> str | None:
    """The parent of a disc folder ("CD 2", "Disc 1", "диск 3"), or None."""
    return os.path.dirname(folder) if DISC_DIR.match(os.path.basename(folder)) else None


def box_rule(outs: dict[str, dict]) -> int:
    """outs: folder -> decision (`decide`), every card of an artist. An auto
    verdict on a disc folder stands only when every disc folder of its set
    (the cards here, and the disc folders with audio on disk) is auto-picked
    on one release; otherwise each of them becomes "album". Returns how many
    were taken back."""
    sets = defaultdict(list)
    for folder in outs:
        parent = disc_set(folder)
        if parent is not None:
            sets[parent].append(folder)
    taken = 0
    for parent, members in sets.items():
        autos = [f for f in members if outs[f]["verdict"] == "auto"]
        if not autos:
            continue
        on_disk = set()
        if os.path.isdir(parent):
            for d in os.listdir(parent):
                p = os.path.join(parent, d)
                if DISC_DIR.match(d) and os.path.isdir(p) and _has_audio(p):
                    on_disk.add(p)
        everyone = set(members) | on_disk
        releases = {outs[f]["pick"] for f in autos}
        if len(autos) == len(everyone) and len(releases) == 1:
            continue
        if len(releases) > 1:
            short = f"auto-picked on {len(releases)} different releases"
        else:
            short = f"{len(autos)} of {len(everyone)} auto-picked"
        for f in autos:
            o = outs[f]
            o["why"] = (f"a set of {len(everyone)} disc folders, {short}: an auto-pick covers the whole set or none"
                        f" (this disc alone: {o['why']})")  # fmt: skip
            o["verdict"], o["box_pick"], o["pick"] = "album", o["pick"], None
            taken += 1
    return taken
