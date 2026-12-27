"""Re-match: an album already in the library onto another release, in place.

`diff` is the dry run: the album's items beside the release's tracks, in
order (disc, track), with the titles and lengths that differ, the counts and
the discs. Nothing is written, no task is made.

Task kind `rematch`, arguments {"album": beets' album id, "release": a
MusicBrainz release id, or "discogs:<id>" for a Discogs release} (and
`plugins`, beets' plugins, as the other import tasks). It holds the work dir's lock. Its state is kept in
<work dir>/rematch/<task id>/ (before.json, manifest.tsv, moves.tsv, the
logs). Steps, each committed before the next:

  aside   the album read from beets' database, the audio hash of each of its
          files (manifest.tsv), then every other file in the album folder
          (rip/, artwork/, the cover, an NFO) moved into a hidden folder
          beside it, `.yamlo-rematch-<task id>`: the same filesystem, so a
          rename. Refused, with nothing moved: an album beets does not have,
          a folder outside the library folder, a file missing or hard-linked,
          audio in the folder that is no item of this album (a split album:
          fix that first).
  import  `beet import -q -I -L --search-id <release> id:<album>` with the
          picked overlay: beets matches the album's own items to the
          release, writes their tags and moves them to the path the new tags
          give. Then the check: each file where beets says it is now, its
          audio hash unchanged (and `flac -t` for FLAC), every item on one
          album of that release with one album artist, as many items as
          before.
  back    the extras into the album's folder now, under the same relative
          paths: `rip/x.log` goes to <album>/rip/x.log, never rip/rip (a
          nesting found in the old folder is flattened). A name taken there
          (a cover the import fetched) keeps the new file; the old one is
          kept beside it as "<name> (before the re-match)", a top-level image
          in artwork/. The hidden folder and the old album folder go once
          empty; beets' artpath follows the cover. An event records the
          result, and whether the album has a cover now. An import beets did not take, or a check with problems,
          stops the task here, the extras back in place.

A Discogs release (a link, "discogs:<id>" or "[r<id>]"; beets here has no
Discogs source) takes the import step another way, as a Discogs pick on
/review does: the release's details written into the album's files through
the guarded write (titles, artist, album, date, the album's own year, label,
catalogue number, country, one disc; the MusicBrainz ids cleared), refused
unless the release lists as many tracks as the album has, each within the tolerance of its
length; then `beet update -a -m` reads the tags and moves the files to the
path they give, and the album gets `discogs_release`. The same checks follow.
What Discogs only spells otherwise stays as it is: the album artist and a
track's artist or title equal but for case, spaces and punctuation
("Some-Band" for "some‐band"), and the year when Discogs has none. With
`keep_titles` (Discogs entries of unofficial releases carry typos) every
title stays.

Why the extras move aside: a re-import from the album's own folder treats
rip/ and artwork/ as subfolders of the source, and filetote nests them
(rip/rip, artwork/artwork). Moved aside, beets sees the audio alone.

A task that fails between steps resumes at its step: `aside` and `back` are
idempotent, and the hidden folder is named in the step results.
"""

import itertools
import json
import os
import re

from . import library, tasks
from . import library_files as lf
from .audio import audio_hash, flac_sound
from .picks import credit, makedirs_as, under
from .picks import teardown as release_lock
from .pipeline import Locked, Stop, lock, make_beets, work_dir
from .text import IMAGE_EXTS, ext_of

KIND = "rematch"
TOLERANCE = 5  # seconds a track may differ from the release's
MBID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
EXTRA_DIRS = ("rip", "artwork")
KEPT = " (before the re-match)"


DISCOGS_ID = re.compile(r"discogs\.com/(?:[\w-]+/)*release/(\d+)|^discogs:(\d+)$|^\[r(\d+)\]$")


def release_id(value: str) -> str | None:
    """A MusicBrainz release id, bare or in a release link; or a Discogs
    release ("discogs:<id>") from its link, "discogs:<id>" or "[r<id>]"."""
    v = (value or "").strip().lower()
    m = DISCOGS_ID.search(v)
    if m:
        return "discogs:" + next(g for g in m.groups() if g)
    if "discogs.com" in v or ("musicbrainz.org" in v and "/release/" not in v):
        return None
    m = MBID.search(v)
    return m.group(0) if m else None


def is_discogs(rid: str) -> bool:
    return (rid or "").startswith("discogs:")


# --- the dry run: the album beside the release ---------------------------------------------


def fetch_release(settings, mbid: str) -> dict:
    """The release with its media and tracks (MusicBrainz, through the cache);
    a Discogs release in the same shape, its details under "info"."""
    from .identify.task import client_for
    from .picks import mb_release

    if is_discogs(mbid):
        return discogs_release(settings, mbid)
    return mb_release(client_for(settings), mbid)


def discogs_release(settings, rid: str) -> dict:
    """A Discogs release as MusicBrainz would answer it: one medium, its
    tracks in order (headings left out). Discogs refuses a request without
    a token."""
    from .identify.task import client_for
    from .net import NetError
    from .net import discogs_release as fetch
    from .picks import discogs_info

    n = rid.split(":", 1)[1]
    if not settings.discogs_token:
        raise NetError("a Discogs release needs a token (YAMLO_DISCOGS_TOKEN); none is set")
    d = fetch(client_for(settings), n, settings.discogs_token)
    if not d or not d.get("tracklist"):
        raise NetError(f"Discogs has no release {n}")
    info = discogs_info(d, n)
    tracks = [{"position": i, "title": t.get("title") or "",
               "length": int(t["seconds"] * 1000) if t.get("seconds") else None}
              for i, t in enumerate(info["tracks"], 1)]  # fmt: skip
    return {"id": rid, "title": info["album"], "artist-credit": [{"name": info["artist"], "joinphrase": ""}],
            "date": info["date"], "country": info["country"], "info": info,
            "media": [{"position": 1, "format": info["media"] or "Discogs", "tracks": tracks}]}  # fmt: skip


DATA_TRACK = "[data track]"


def release_tracks(rel: dict) -> list[dict]:
    """The release's audio tracks, as beets imports them: a video track (a
    DVD's clips) or a data track is not one (beets' ignore_video_tracks and
    ignore_data_tracks, both on by default)."""
    out = []
    for m in sorted(rel.get("media") or [], key=lambda m: m.get("position") or 0):
        for n, t in enumerate(m.get("tracks") or [], 1):
            rec = t.get("recording") or {}
            if rec.get("video") or (t.get("title") or rec.get("title")) == DATA_TRACK:
                continue
            ms = t.get("length") or rec.get("length")
            out.append({"disc": m.get("position") or 1, "track": int(t.get("position") or n),
                        "title": t.get("title") or rec.get("title") or "",
                        "seconds": round(ms / 1000, 1) if ms else None})  # fmt: skip
    return out


def _norm(s: str) -> str:
    return re.sub(r"\W+", "", (s or "").casefold())


def _differs(a: dict, b: dict) -> int:
    out = int(_norm(a.get("title")) != _norm(b["title"]))
    if a.get("length") and b["seconds"] is not None:
        out += abs(a["length"] - b["seconds"]) > TOLERANCE
    return out


def pairs(items: list[dict], theirs: list[dict]) -> list[tuple[dict | None, dict | None]]:
    """The album's items beside the release's tracks: in order, or by their
    track numbers (across the release, as beets numbers them, or within each
    medium), whichever puts the fewest titles and lengths apart. By number,
    an album that is a part of its release (a box's one disc, a deluxe
    edition's bonus tracks) sits beside its own tracks: every release track
    is listed, an item no number places comes last."""
    by_order = list(itertools.zip_longest(items, theirs))

    def by(key_of_item, key_of_track) -> list:
        at = {key_of_track(n, b): n for n, b in enumerate(theirs)}
        placed: dict[int, dict] = {}
        rest = []
        for a in items:
            n = at.get(key_of_item(a))
            if n is None or n in placed:
                rest.append(a)
            else:
                placed[n] = a
        return [(placed.get(n), b) for n, b in enumerate(theirs)] + [(a, None) for a in rest]

    overall = by(lambda a: a.get("track"), lambda n, b: n + 1)
    per_medium = by(lambda a: (a.get("disc") or 1, a.get("track")), lambda n, b: (b["disc"], b["track"]))

    def cost(rows) -> int:
        return sum(_differs(a, b) for a, b in rows if a and b) + sum(1 for a, b in rows if a and not b)

    return min((by_order, overall, per_medium), key=cost)  # the first of equals: in order


def diff(album: dict, rel: dict) -> dict:
    """The album's items (by disc and track) beside the release's tracks (by
    medium and position), pair by pair (`pairs`)."""
    items, theirs = album["items"], release_tracks(rel)
    rows = []
    for i, (a, b) in enumerate(pairs(items, theirs)):
        row: dict = {"n": i + 1, "item": None, "release": b}
        if a:
            secs = round(a["length"], 1) if a.get("length") else None
            row["item"] = {"id": a["id"], "disc": a.get("disc"), "track": a.get("track"), "title": a.get("title") or "",
                           "seconds": secs, "file": os.path.basename(a["path"])}  # fmt: skip
        if a and b:
            row["title_differs"] = _norm(a.get("title")) != _norm(b["title"])
            if row["item"]["seconds"] is not None and b["seconds"] is not None:
                row["delta"] = round(row["item"]["seconds"] - b["seconds"], 1)
                row["length_differs"] = abs(row["delta"]) > TOLERANCE
        rows.append(row)
    discs = {t["disc"] for t in theirs}  # media without an audio track are not discs to beets
    media = [m for m in rel.get("media") or [] if (m.get("position") or 1) in discs]
    out = {
        "album": {k: album.get(k) for k in ("id", "albumartist", "album", "mb_albumid", "folder", "tracks")},
        "release": {"id": rel.get("id"), "title": rel.get("title"), "artist": credit(rel.get("artist-credit")),
                    "date": rel.get("date"), "country": rel.get("country"),
                    "media": [m.get("format") for m in media], "tracks": len(theirs)},
        "count": {"album": len(items), "release": len(theirs)},
        "discs": {"album": len({i.get("disc") or 1 for i in items}), "release": len(media)},
        "titles_differ": sum(bool(r.get("title_differs")) for r in rows),
        "lengths_differ": sum(bool(r.get("length_differs")) for r in rows),
        "missing": sum(1 for r in rows if r["release"] and not r["item"]),
        "extra": sum(1 for r in rows if r["item"] and not r["release"]),
        "tracks": rows,
    }  # fmt: skip
    on = (album.get("attributes") or {}).get("discogs_release")
    out["same_release"] = album.get("mb_albumid") == rel.get("id") or (on and f"discogs:{on}" == rel.get("id"))
    out["same_release"] = bool(out["same_release"])
    return out


def refusal(settings, a: dict) -> str:
    """Why the task would refuse this album (a file missing or hard-linked,
    a folder shared with another album), or "": the dry run says it first."""
    try:
        check_album(settings, a, a.get("id"))
    except tasks.Stopped as e:
        return str(e)
    return ""


# --- the task -------------------------------------------------------------------------------


def setup(run: tasks.Run, first: str) -> None:
    """The work dir's lock and beets, for a task that changes the library."""
    try:
        run.ctx["lock"] = lock(work_dir(run.settings), run.task["kind"], holder=f"task:{run.id}")
    except Locked as e:
        raise tasks.Stopped(str(e)) from None
    try:
        run.ctx["beets"] = make_beets(run.settings, str(run.settings.music_root or ""), run.args.get("plugins"))
    except Stop as e:
        raise tasks.Stopped(str(e)) from None


def read_album(beets, album_id: int) -> dict | None:
    conn = library.connect_ro(beets.library_db)
    try:
        return library.album(conn, int(album_id), beets.library_dir)
    finally:
        conn.close()


def state_dir(run: tasks.Run) -> str:
    return os.path.join(work_dir(run.settings), "rematch", str(run.id))


def aside_dir(folder: str, task_id: int) -> str:
    return os.path.join(os.path.dirname(folder), f".yamlo-rematch-{task_id}")


def _load(path: str) -> dict:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _save(path: str, data: dict) -> None:
    with open(path + ".new", "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
    os.replace(path + ".new", path)


def check_album(settings, a: dict | None, album_id) -> str:
    """The album's folder, or `Stopped` with why it cannot be re-matched."""
    if a is None:
        raise tasks.Stopped(f"beets has no album {album_id}")
    if not a["items"]:
        raise tasks.Stopped(f"album {album_id} has no items")
    folder, lib = a["folder"], str(settings.library_dir or "")
    if not lib or not under(folder, lib) or os.path.normpath(folder) == os.path.normpath(lib):
        raise tasks.Stopped(f"the album's folder {folder} is not an album folder inside the library folder")
    paths = [i["path"] for i in a["items"]]
    missing = [p for p in paths if not os.path.isfile(p)]
    if missing:
        raise tasks.Stopped(f"{len(missing)} files of the album are not there, e.g. {missing[0]}")
    linked = [p for p in paths if os.stat(p).st_nlink > 1]
    if linked:
        raise tasks.Stopped(f"hard-linked: {linked[0]} (a tag write would change the other name's file)")
    mine = set(paths)
    others = [p for p in lf.walk([folder]) if p not in mine]
    if others:
        raise tasks.Stopped(f"the folder holds {len(others)} audio files of no item of this album (a split album: "
                            f"fix that first), e.g. {os.path.relpath(others[0], folder)}")  # fmt: skip
    return folder


def move_aside(folder: str, keep: set[str], aside: str) -> int:
    """Every file under the folder but the album's own items into `aside`,
    by relative path; the folders that empties go (the folder itself stays)."""
    n = 0
    for dp, dns, fns in os.walk(folder):
        dns.sort()
        for f in sorted(fns):
            p = os.path.join(dp, f)
            if p in keep:
                continue
            dst = os.path.join(aside, os.path.relpath(p, folder))
            makedirs_as(os.path.dirname(dst))
            os.rename(p, dst)
            n += 1
    for dp, _, _ in sorted(os.walk(folder), key=lambda w: -len(w[0])):
        if dp != folder and not os.listdir(dp):
            os.rmdir(dp)
    return n


def step_aside(run: tasks.Run) -> dict:
    beets = run.ctx["beets"]
    st = state_dir(run)
    os.makedirs(st, exist_ok=True)
    path = os.path.join(st, "before.json")
    if os.path.exists(path):  # a resumed step: the album may be half aside already
        before = _load(path)
    else:
        aid = int(run.args["album"])
        rel = release_id(str(run.args.get("release", "")))
        if not rel:
            raise tasks.Stopped("no release id given (MusicBrainz, or discogs:<id>)")
        a = read_album(beets, aid)
        folder = check_album(run.settings, a, aid)
        paths = [i["path"] for i in a["items"]]
        lf.manifest(paths, os.path.join(st, "manifest.tsv"), run.settings.workers)
        before = {"album": aid, "release": rel, "folder": folder, "mb_albumid": a.get("mb_albumid"),
                  "albumartist": a.get("albumartist"), "title": a.get("album"), "artpath": a.get("artpath") or "",
                  "year": a.get("year"),
                  "items": [{"id": i["id"], "path": i["path"], "title": i.get("title")} for i in a["items"]],
                  "aside": aside_dir(folder, run.id)}  # fmt: skip
        _save(path, before)
    keep = {i["path"] for i in before["items"]}
    n = move_aside(before["folder"], keep, before["aside"]) if os.path.isdir(before["folder"]) else 0
    return {"album": before["album"], "folder": before["folder"], "tracks": len(keep), "aside": before["aside"],
            "extras_aside": n}  # fmt: skip


def locate(beets, finals: list[str]) -> list[dict | None]:
    """beets' row for each path (id, album id, release, album artist), or None."""
    conn = library.connect_ro(beets.library_db)
    try:
        cols = library.columns(conn, "items")
        fields = [c for c in ("id", "album_id", "mb_albumid", "albumartist") if c in cols]
        out = []
        for p in finals:
            forms = library.stored(p, beets.library_dir)
            r = conn.execute(f"SELECT {', '.join(fields)} FROM items WHERE path IN ({', '.join('?' * len(forms))})",
                             forms).fetchone()  # fmt: skip
            out.append(dict(r) if r else None)
        return out
    finally:
        conn.close()


def check_files(before: list[dict], finals: list[str], manifest: dict) -> list[str]:
    """Each file where beets put it, gone from where it was, its audio as before."""
    problems = []
    for item, dst in zip(before, finals, strict=True):
        src = item["path"]
        if dst != src:
            p = lf.check_one(src, dst, *manifest.get(src, (None, None)))
        elif not os.path.exists(dst):
            p = ["file missing"]
        else:
            p = []
            if audio_hash(dst) != manifest.get(src):
                p.append("audio differs")
            if dst.endswith(".flac") and not flac_sound(dst):
                p.append("flac -t failed")
        problems += [f"{os.path.basename(dst)}: {x}" for x in p]
    return problems


def discogs_tags(run: tasks.Run, before: dict) -> str:
    """The Discogs release's details written into the album's files through
    the guarded write: "" when written, else why not (nothing written then,
    or every file as it was: a refused write puts its file back)."""
    from mediafile import MediaFile

    from .net import NetError
    from .picks import ORIGINAL, _ymd, append_tsv, original_ymd
    from .write import WriteRefused, guarded

    try:
        info = fetch_release(run.settings, before["release"])["info"]
    except NetError as e:
        return f"failed: Discogs release {before['release']}: {e}"
    tracks, paths = info["tracks"], [i["path"] for i in before["items"]]
    if len(tracks) != len(paths):
        return f"not-taken: the release lists {len(tracks)} tracks, the album has {len(paths)}"
    media = [MediaFile(p) for p in paths]
    lengths = [m.length or 0 for m in media]
    bad = [f"{n}: {os.path.basename(p)} is {got:.0f}s, {t.get('title')} {t['seconds']:.0f}s"
           for n, (p, got, t) in enumerate(zip(paths, lengths, tracks, strict=True), 1)
           if t.get("seconds") is not None and abs(got - float(t["seconds"])) > TOLERANCE]  # fmt: skip
    if bad:
        return "not-taken: lengths differ from the release: " + "; ".join(bad[:5])
    artists = {t.get("artist") or info.get("artist") or "" for t in tracks}
    albumartist = info.get("artist") or (artists.pop() if len(artists) == 1 else "Various Artists")
    here = before.get("albumartist") or ""

    def spelled(theirs: str, ours: str) -> str:
        return ours if ours and _norm(theirs) == _norm(ours) else theirs

    albumartist = spelled(albumartist, here)
    year, month, day = _ymd(info.get("date"))
    if not year and str(before.get("year") or "").isdigit() and int(before["year"]):
        year, month, day = int(before["year"]), None, None
    original = original_ymd({"date": year, **{k: v for k, v in info.items() if v}},
                            [tuple(getattr(m, k) for k in ORIGINAL) for m in media])  # fmt: skip
    keep = bool(run.args.get("keep_titles"))
    log = os.path.join(state_dir(run), "tag-writes.tsv")
    for n, (p, t, item) in enumerate(zip(paths, tracks, before["items"], strict=True), 1):
        title = item.get("title") or "" if keep else spelled(t.get("title") or "", item.get("title") or "")
        fields = {"title": title, "artist": spelled(t.get("artist") or info.get("artist") or albumartist, here),
                  "albumartist": albumartist, "album": info.get("album"), "track": n, "tracktotal": len(tracks),
                  "disc": 1, "disctotal": 1, "year": year, "month": month, "day": day,
                  **(dict(zip(ORIGINAL, original, strict=True)) if original[0] else {}),
                  "comp": albumartist == "Various Artists", "label": info.get("label") or None,
                  "catalognum": info.get("catno") or None, "country": info.get("country") or None,
                  "media": info.get("media") or None, "comments": info.get("comment") or None}  # fmt: skip
        fields.update(dict.fromkeys(MB_TAGS))

        def change(path, fields=fields):
            m = MediaFile(path)
            for k, v in fields.items():
                setattr(m, k, v)
            m.save()

        try:
            guarded(p, change, lambda ev: append_tsv(log, [[ev["time"], run.id, ev["path"], ev["hash"]]]))
        except WriteRefused as e:
            return f"failed: the tag write to {os.path.basename(p)} was refused ({e}); the file is as it was"
    return ""


# the MusicBrainz ids a Discogs re-match clears from the files
MB_TAGS = ("mb_albumid", "mb_trackid", "mb_releasetrackid", "mb_releasegroupid", "mb_albumartistid", "mb_artistid")


def step_import(run: tasks.Run) -> dict:
    beets = run.ctx["beets"]
    st = state_dir(run)
    before = _load(os.path.join(st, "before.json"))
    moves = os.path.join(st, "moves.tsv")
    logs = {"movelog": moves, "doubles": os.path.join(st, "doubles-refused.tsv"),
            "ambiguous": os.path.join(st, "ambiguous.tsv")}  # fmt: skip
    discogs = is_discogs(before["release"])
    if discogs:
        why = discogs_tags(run, before)
        if why:
            out = {"status": why.split(":", 1)[0], "moved": 0, "folder_after": before["folder"],
                   "album_after": before["album"], "problems": [why.split(": ", 1)[1]]}  # fmt: skip
            _save(os.path.join(st, "after.json"), {**out, "finals": [i["path"] for i in before["items"]]})
            return out
        proc = beets.run(["-c", beets.overlay("picked"), "update", "-a", "-m", f"id:{before['album']}"], logs)
        if proc.returncode == 0:
            r = beets.run(["modify", "-a", "-y", "-M", "-W", f"id:{before['album']}",
                           f"discogs_release={before['release'].split(':', 1)[1]}"])  # fmt: skip
            proc.stdout += r.stdout
            proc.stderr += r.stderr
            proc.returncode = r.returncode
    else:
        proc = beets.import_folders([f"id:{before['album']}"], overlay="picked", logs=logs,
                                    search_ids=[before["release"]], decided=True,
                                    log_file=os.path.join(st, "import.log"), from_library=True)  # fmt: skip
    with open(os.path.join(st, "beet.log"), "a", encoding="utf-8") as fh:
        fh.write(proc.stdout + proc.stderr)
    moved = lf.read_moves(moves)
    finals = [moved.get(i["path"], i["path"]) for i in before["items"]]
    out = {"status": "rematched", "moved": sum(f != i["path"] for f, i in zip(finals, before["items"], strict=True)),
           "folder_after": library.folder_of(finals), "problems": []}  # fmt: skip
    rows = locate(beets, finals)
    albums = sorted({r["album_id"] for r in rows if r})
    out["album_after"] = albums[0] if len(albums) == 1 else None
    if proc.returncode != 0:
        out.update(status="failed", problems=[f"beet exited {proc.returncode} (beet.log)"])
    elif (
        not discogs
        and not out["moved"]
        and all(r and r.get("mb_albumid") == before["mb_albumid"] for r in rows)
        and (before["mb_albumid"] != before["release"])
    ):
        out.update(status="not-taken", problems=["beets did not take the release (import.log, beet.log)"])
    elif not discogs and skipped(os.path.join(st, "import.log")):
        # onto the release it is on already, the ids say nothing: beets' log does
        out.update(status="not-taken", problems=["beets skipped the album (import.log, beet.log)"])
    else:
        problems = check_files(before["items"], finals, lf.read_manifest(os.path.join(st, "manifest.tsv")))
        lost = [f for f, r in zip(finals, rows, strict=True) if r is None]
        if lost:
            problems.append(f"{len(lost)} files beets does not list, e.g. {lost[0]}")
        if len(albums) > 1:
            problems.append(f"the items are on {len(albums)} albums in beets: {albums}")
        want = "" if discogs else before["release"]
        other = sorted({r.get("mb_albumid") or "" for r in rows if r and (r.get("mb_albumid") or "") != want})
        if other:
            problems.append(f"items on another release than {before['release']}: {other}")
        artists = {(r.get("albumartist") or "") for r in rows if r}
        if len(artists) != 1 or "" in artists:
            problems.append(f"album artists across the items: {sorted(artists)}")
        if out["album_after"] is not None:
            a = read_album(beets, out["album_after"])
            if a is not None and a["tracks"] != len(before["items"]):
                problems.append(f"the album has {a['tracks']} items, {len(before['items'])} before")
        if problems:
            out.update(status="problems", problems=problems)
    _save(os.path.join(st, "after.json"), {**out, "finals": finals})
    return {k: v for k, v in out.items() if k != "finals"}


def skipped(log: str) -> bool:
    """Whether beets' import log says that it left the album as it was."""
    if not os.path.exists(log):
        return False
    with open(log, encoding="utf-8", errors="replace") as fh:
        return any(line.startswith(("skip ", "duplicate-skip ")) for line in fh)


def nested(folder: str) -> list[str]:
    """Paths under the folder that repeat rip/rip or artwork/artwork."""
    out = []
    for dp, _, _ in os.walk(folder):
        parts = os.path.relpath(dp, folder).split(os.sep)
        if any(a == b and a in EXTRA_DIRS for a, b in zip(parts, parts[1:], strict=False)):
            out.append(dp)
    return out


def plan_back(aside: str, target: str) -> list[tuple[str, str]]:
    """(from, to) for each file kept aside: the same relative path under the
    album's folder, rip/rip flattened to rip; a name taken there keeps the
    new file, and the old one goes beside it as "<name> (before the
    re-match)" (a top-level image into artwork/)."""
    plan, taken = [], set()
    for dp, dns, fns in os.walk(aside):
        dns.sort()
        for f in sorted(fns):
            src = os.path.join(dp, f)
            parts = os.path.relpath(src, aside).split(os.sep)
            while len(parts) > 2 and parts[0] in EXTRA_DIRS and parts[1] == parts[0]:
                parts.pop(1)
            dst = os.path.join(target, *parts)
            if os.path.exists(dst) or dst in taken:
                stem, ext = os.path.splitext(parts[-1])
                name = f"{stem}{KEPT}{ext}"
                top_image = len(parts) == 1 and ext_of(f) in IMAGE_EXTS
                dst = os.path.join(target, "artwork", name) if top_image else os.path.join(os.path.dirname(dst), name)
                if os.path.exists(dst) or dst in taken:
                    raise tasks.Stopped(f"{dst} exists: the extras stay in {aside}")
            taken.add(dst)
            plan.append((src, dst))
    return plan


def prune(folder: str, stop: str) -> int:
    """Empty folders under `folder`, the folder itself, then its parents up to
    `stop` (not included), each only when empty. Returns how many went."""
    n = 0
    if os.path.isdir(folder):
        for dp, _, _ in sorted(os.walk(folder), key=lambda w: -len(w[0])):
            if not os.listdir(dp):
                os.rmdir(dp)
                n += 1
    d = os.path.dirname(folder)
    while under(d, stop) and os.path.normpath(d) != os.path.normpath(stop) and os.path.isdir(d) and not os.listdir(d):
        os.rmdir(d)
        n += 1
        d = os.path.dirname(d)
    return n


def step_back(run: tasks.Run) -> dict:
    beets = run.ctx["beets"]
    st = state_dir(run)
    before = _load(os.path.join(st, "before.json"))
    after = _load(os.path.join(st, "after.json"))
    target = after["folder_after"] or before["folder"]
    aside = before["aside"]
    plan = plan_back(aside, target) if os.path.isdir(aside) else []
    for src, dst in plan:
        makedirs_as(os.path.dirname(dst))
        os.rename(src, dst)
    prune(aside, os.path.dirname(aside))
    if os.path.normpath(before["folder"]) != os.path.normpath(target):
        prune(before["folder"], str(run.settings.library_dir))
    out = {"status": after["status"], "album_before": before["album"], "album_after": after.get("album_after"),
           "release_before": before["mb_albumid"], "release": before["release"], "folder_before": before["folder"],
           "folder_after": target, "tracks": len(before["items"]), "moved": after["moved"], "extras": len(plan),
           "problems": list(after["problems"])}  # fmt: skip
    # beets' artpath: the import found the cover gone and dropped it; it follows the cover
    old_art = before.get("artpath") or ""
    if old_art and under(old_art, before["folder"]) and after.get("album_after") is not None:
        rel = os.path.relpath(old_art, before["folder"])
        new_art = next((d for s, d in plan if os.path.relpath(s, aside) == rel), None)
        now = read_album(beets, after["album_after"]) or {}
        if new_art and not (now.get("artpath") and os.path.exists(now["artpath"])):
            r = beets.run(["modify", "-a", "-y", "-M", "-W", f"id:{after['album_after']}", f"artpath={new_art}"])
            out["artpath"] = new_art if r.returncode == 0 else ""
            if r.returncode != 0:
                out["problems"].append(f"artpath not set: beet modify exited {r.returncode}")
    art = (read_album(beets, after["album_after"]) or {}).get("artpath") if after.get("album_after") is not None else ""
    out["cover"] = bool(art and os.path.isfile(art))
    found = nested(target)
    if found:
        out["problems"].append(f"nested extras: {found[:5]}")
        if out["status"] == "rematched":
            out["status"] = "problems"
    tasks.event(run.conn, "rematched" if out["status"] == "rematched" else "rematch stopped", run.task["who"],
                run.id, **out)  # fmt: skip
    if out["status"] != "rematched":
        raise tasks.Stopped(f"{out['status']}: {'; '.join(out['problems'])[:600]}; the extras are back in {target}")
    return out


tasks.kind(KIND, [("aside", step_aside), ("import", step_import), ("back", step_back)], setup=setup,
           teardown=release_lock)  # fmt: skip


def open_task(conn, album_id: int) -> dict | None:
    """A rematch, set-albumartist or split-pair task still open for this
    album: queued, running, or failed (a failed re-match may hold the extras
    aside: resume it)."""
    r = conn.execute(
        "SELECT id, kind, state FROM tasks WHERE state IN ('queued', 'running', 'failed') AND ("
        "(kind IN ('rematch', 'set-albumartist', 'whole-rematch', 'whole-undo') AND json_extract(args, '$.album') = ?)"
        " OR (kind = 'split-pair' AND EXISTS (SELECT 1 FROM json_each(tasks.args, '$.albums') WHERE value = ?)))"
        " ORDER BY id LIMIT 1",
        (int(album_id), int(album_id)),
    ).fetchone()
    return dict(r) if r else None


def queue(conn, album_id: int, release: str, who: str = "", **opts) -> int:
    return tasks.enqueue(conn, KIND, {"album": int(album_id), "release": release, **opts}, who=who)
