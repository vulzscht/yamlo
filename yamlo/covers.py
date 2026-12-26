"""Covers: every album's cover looked at, and a person's choice applied.

Task kinds:
  covers-lookup the odd albums (or one album) looked up by their ids:
                Discogs, iTunes, Deezer (yamlo.cover_lookup); the images
                fetched once into <data>/cover-web, for the page's preview
                and the apply.
  covers-scan   over beets' library (read-only): each album's cover and what
                is odd about it, into the `covers` table (PROBLEMS below), with
                the candidates a person may choose from:
                  - the album folder's own images, from every subfolder,
                    `artwork/` first (a narrow strip is flagged: a disc's
                    edge, a spine, an obi). Not an image set aside as not
                    this album's front: "<name> (<why>, was the cover)" for
                    any why but "replaced" (wrong, cleared, a rip's proof);
                    a replaced cover stays a choice, to go back to;
                  - a sleeve's front panel cropped from an image about 2:1:
                    the left square past the spine, or the right square;
                    or any square a person draws on any of these images
                    (a crop `box`, in the image's pixels), or a box of any
                    shape up to 2:1 for a front that is not square (the
                    album then stays decided, not odd for its shape); a scan made on its
                    side is turned first (`turn`: 90, 180 or 270 degrees
                    clockwise, for a whole image or a crop);
                  - two images joined where they overlap (`join`: a 12"
                    sleeve scanned in two parts), then a square drawn on
                    the joined image (yamlo.join);
                  - the Cover Art Archive's front of the release, then of the
                    release group (with `caa: true` the scan asks whether
                    they exist: one HEAD each, cached);
                  - what a lookup found by the album's ids on Discogs, iTunes
                    and Deezer (`web`; yamlo.cover_lookup), kept with the
                    row while the ids stay the same;
                  - a URL the person pastes, or no cover at all (clear);
                  - the current cover itself, re-saved (`shrink`) when it is
                    too big for a music server: a JPEG as any new image is.
                An album whose folder is not there (beets' rows point at files
                moved away) has that one problem, `no-folder`, and no choice
                applies to it: its library-remove is planned instead.
                Never a search by artist and title: it hands back other
                albums' covers.
  covers-new    the same for the albums the table does not have as beets
                has them now: new ones, and those with another folder, cover
                file, name or release. The worker queues it after any task
                that left some (an import, a re-match, a delete), once there
                has been a covers-scan. Albums beets no longer has are gone
                from the page too.
  cover-apply   one album, one choice: the new cover.jpg is written (none for
                clear), the old cover goes into `artwork/` under a name that
                says it was the cover (numbered, never over another file),
                and the image is embedded into every audio file through the
                guarded write (the audio hash must not move). A file with
                another hard link is not embedded into: the other name may
                be what the torrent client seeds, which a write would
                change. The cover.jpg is still written (a music server
                takes it first), and the result says how many files were
                left and how many of them are still seeded. Holds the work
                dir's lock.

A crop or a join reads its images and never changes them: the square is cut from the
bytes read, and the new cover.jpg is written beside it. (When the image is
the current cover itself, it is kept in `artwork/` as any replaced cover is,
byte for byte.)

A new image is a JPEG at quality 92, at most 3000 px a side; a JPEG that
already fits is taken byte for byte.

The `covers` row of an album: `path` its folder; `problems` [{code,
detail}]; `candidates` with the current cover first (kind "current", with
the album's names, ids, size, dimensions and md5); `decision` the last
choice, who made it and what it did; `state` odd | ok | applied | kept |
partial | gone; `version`, sent back as If-Match by a write.
"""

import csv
import hashlib
import io
import ipaddress
import json
import logging
import os
import re
import socket
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from . import cover_lookup, db, library, tasks, write
from .net import COVERARTARCHIVE, NetError
from .review import UUID, Refused
from .text import AUDIO_EXTS, COVER_NAMES, IMAGE_EXTS, SKIP_DIRS, ext_of
from .thumbs import mended
from .wholes import store as wholes

log = logging.getLogger("yamlo.covers")

SQUARE = (0.8, 1.25)  # width / height of a cover
SLEEVE = (1.8, 2.6)  # an image this wide is offered cropped to its front panel (a scan has margins)
STRIP = 2.6  # narrower than this either way: not a front
TURNS = (0, 90, 180, 270)  # degrees clockwise a scan made on its side is turned
BOX_RATIO = 2.0  # a box a person draws: its longest side over its shortest, at most
NUDGE = 4  # px a square may be past the image's edge (the page's rounding) and be moved back inside
BOX_MIN = 300  # px a side, at least, of a square a person crops
MAX_BYTES = 20_000_000  # a music server refuses to serve a bigger cover (Navidrome: 20 MB)
SPINE = 0.06  # of a sleeve's height, skipped left of the front panel
MAX_PX = 3000
QUALITY = 92
FETCH_LIMIT = 50_000_000
LOCAL_SHOWN = 60  # images of one folder kept as candidates
SOURCE = "@source/"  # a path under the torrent folder the album's files are seeded from, not the album's folder
CAA_ERRORS = 5  # this many failed HEADs in a row stop the scan's CAA step
# an earlier cover kept in artwork/, and why it went (keep_old, and the scripts before it)
SET_ASIDE = re.compile(r"\(([^()]*), was the cover\)(?: \d+)?$")
CHOICES = ("local", "crop", "join", "shrink", "embedded", "caa-release", "caa-group", "web", "url", "clear", "keep")
PROBLEMS = {
    "no-folder": "the album's folder is not there: beets' rows point at files moved away",
    "no-cover": "no cover",
    "unreadable": "not an image that can be read",
    "non-square": "far from square",
    "oversize": "over 20 MB",
    "same-image": "the same image as on albums of other titles",
    "no-caa-front": "no front on the Cover Art Archive for the release",
}
DONE_STATES = ("applied", "kept", "partial")
APPLY = "cover-apply"
SCAN = "covers-scan"
NEW = "covers-new"
NEW_AGAIN_HOURS = 6  # a covers-new that failed is not queued again before
LOOKUP = "covers-lookup"


# --- reading beets' library and the images ---------------------------------------------


def beets_albums(path, album_id: int | None = None, base: str = "") -> list[dict]:
    """The albums of beets' library.db (read-only): id, names, artpath, the
    MusicBrainz ids, the items' paths and the folder that holds them, every
    path absolute (beets keeps them relative to its music directory, `base`)."""
    if not path or not Path(path).is_file():
        raise tasks.Stopped("no beets library: set YAMLO_BEETS_LIBRARY")
    conn = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True, timeout=10)
    try:
        conn.row_factory = sqlite3.Row
        cols = {r[1] for r in conn.execute("PRAGMA table_info(albums)")}
        names = ("album", "albumartist", "mb_albumid", "mb_releasegroupid", "barcode", "catalognum")
        want = [c for c in (*names, "artpath") if c in cols]
        where, params = (" WHERE id = ?", (album_id,)) if album_id is not None else ("", ())
        albums = {}
        for r in conn.execute(f"SELECT {', '.join(['id', *want])} FROM albums{where}", params):
            a = {"id": int(r["id"]), "items": []}
            for c in names:
                a[c] = str(r[c] or "") if c in want else ""
            art = r["artpath"] if "artpath" in want else None
            a["artpath"] = library.path_of(art, base) if art else ""
            albums[a["id"]] = a
        iw = " WHERE album_id = ?" if album_id is not None else " WHERE album_id IS NOT NULL"
        for aid, p in conn.execute(f"SELECT album_id, path FROM items{iw}", params):
            if aid in albums and p:
                albums[aid]["items"].append(library.path_of(p, base))
    finally:
        conn.close()
    for a in albums.values():
        dirs = sorted({os.path.dirname(p) for p in a["items"]})
        if dirs:
            a["folder"] = dirs[0] if len(dirs) == 1 else os.path.commonpath(dirs)
        else:
            a["folder"] = os.path.dirname(a["artpath"]) if a["artpath"] else ""
    return [albums[k] for k in sorted(albums)]


def albums_of(conn, settings, album_id: int | None = None) -> list[dict]:
    """The library's albums: beets', and those kept as whole discs."""
    if album_id is not None and wholes.is_whole(album_id):
        a = wholes.get(conn, album_id)
        return [wholes.cover_view(a)] if a else []
    out = beets_albums(settings.beets_library, album_id, str(settings.library_dir or ""))
    return out + ([wholes.cover_view(a) for a in wholes.all_there(conn)] if album_id is None else [])


def md5_of(path: str) -> str:
    h = hashlib.md5()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def image_info(path: str) -> dict:
    """size, width, height, format; `unreadable` when Pillow cannot open it."""
    from PIL import Image

    d = {"size": os.path.getsize(path), "width": None, "height": None, "format": ""}
    try:
        with Image.open(path) as im:
            d["width"], d["height"] = im.size
            d["format"] = (im.format or "").lower()
    except Exception:  # noqa: BLE001 -- any failure to read is the finding
        d["unreadable"] = True
    return d


def bytes_info(data: bytes) -> dict:
    """image_info() of an image held in memory."""
    from PIL import Image

    d = {"size": len(data), "width": None, "height": None, "format": ""}
    try:
        with Image.open(io.BytesIO(data)) as im:
            d["width"], d["height"] = im.size
            d["format"] = (im.format or "").lower()
    except Exception:  # noqa: BLE001 -- any failure to read is the finding
        d["unreadable"] = True
    return d


def embedded_front(path: str) -> bytes | None:
    """The cover embedded in an audio file: its front picture, or the first
    one when none is marked front (what a music server shows when the
    folder has no cover file); None when it carries none."""
    from mediafile import ImageType, MediaFile

    try:
        ims = MediaFile(path).images or []
    except Exception:  # noqa: BLE001 -- a file mediafile cannot read carries none it can give
        return None
    if not ims:
        return None
    return next((i for i in ims if i.type == ImageType.front), ims[0]).data or None


def audio_inside(folder: str, rel: str) -> str:
    """The real path of an audio file under the album's folder; "" when it
    leads out of it, is not audio or is not there."""
    root = os.path.realpath(folder) if folder else ""
    p = os.path.realpath(os.path.join(root, rel)) if root else ""
    ok = p and os.path.commonpath([root, p]) == root and ext_of(p) in AUDIO_EXTS and os.path.isfile(p)
    return p if ok else ""


def ratio(info: dict) -> float | None:
    w, h = info.get("width"), info.get("height")
    return w / h if w and h else None


def crop_box(width: int, height: int, side: str = "left") -> tuple[int, int, int, int]:
    """A sleeve's front panel: the left square past the spine (~6% of the
    height), or the right square."""
    if side == "right":
        return max(0, width - height), 0, width, height
    s = int(height * SPINE)
    return s, 0, min(width, s + height), height


def set_aside(rel: str) -> bool:
    """An old cover set aside as not the front (wrong, cleared, a rip's
    proof): never offered again. A replaced one is."""
    m = SET_ASIDE.search(os.path.splitext(os.path.basename(rel))[0])
    return bool(m) and m.group(1).strip().casefold() != "replaced"


def local_images(folder: str) -> list[str]:
    """Image files under the folder (paths relative to it), set_aside()
    ones left out: `artwork/` first, then the rest in name order."""
    out = []
    if not folder or not os.path.isdir(folder):
        return out
    for dp, dns, fns in os.walk(folder):
        dns[:] = sorted(d for d in dns if d not in SKIP_DIRS and not d.startswith((".", "@")))
        for f in fns:
            if ext_of(f) in IMAGE_EXTS and not f.startswith(".") and not set_aside(f):
                out.append(os.path.relpath(os.path.join(dp, f), folder))
    return sorted(out, key=lambda r: (r.split(os.sep)[0].casefold() != "artwork" or os.sep not in r, r.casefold()))


def downloads_dirs(root) -> dict[tuple[int, int], str]:
    """(device, inode) -> the folder, of every file under the downloads folder
    that has another link (what the torrent client seeds and the library
    links to)."""
    out: dict[tuple[int, int], str] = {}
    if not root or not os.path.isdir(root):
        return out
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d not in SKIP_DIRS]
        for n in fns:
            try:
                st = os.lstat(os.path.join(dp, n))
            except OSError:
                continue
            if st.st_nlink > 1:
                out[(st.st_dev, st.st_ino)] = dp
    return out


def source_of(a: dict, index: dict, root) -> tuple[str, str] | None:
    """The torrent folder the album's files are hard links of: (the folder its
    images are taken from, the album's own folder relative to it). The import
    links the audio only, so a rip's scans stay there. One level up from the
    album's folder (a disc's folder: the release's scans sit beside it), never
    the downloads folder itself; None when no file is seeded."""
    dirs = set()
    for p in a["items"]:
        try:
            st = os.stat(p)
        except OSError:
            continue
        if st.st_nlink > 1 and (st.st_dev, st.st_ino) in index:
            dirs.add(index[(st.st_dev, st.st_ino)])
    if not dirs or not root:
        return None
    top = os.path.realpath(root)
    own = os.path.realpath(os.path.commonpath(sorted(dirs)))
    if own == top or os.path.commonpath([top, own]) != top:
        return None
    up = os.path.dirname(own)
    base = up if up != top else own
    return base, os.path.relpath(own, base) if base != own else ""


def has_audio(folder: str) -> bool:
    return any(ext_of(f) in AUDIO_EXTS for _, _, fns in os.walk(folder) for f in fns)


def source_images(base: str, own: str = "") -> list[str]:
    """Image files under the torrent folder (paths relative to it): the
    album's own folder and what has no audio (scans, artwork), never another
    album's or disc's folder; set_aside() ones left out."""
    out = []
    if not base or not os.path.isdir(base):
        return out
    mine = os.path.join(base, own) if own else base
    for dp, dns, fns in os.walk(base):
        keep = []
        for d in sorted(dns):
            if d in SKIP_DIRS or d.startswith("."):
                continue
            sub = os.path.join(dp, d)
            if os.path.commonpath([sub, mine]) in (sub, mine) or not has_audio(sub):
                keep.append(d)
        dns[:] = keep
        for f in fns:
            if ext_of(f) in IMAGE_EXTS and not f.startswith(".") and not set_aside(f):
                out.append(os.path.relpath(os.path.join(dp, f), base))
    return sorted(out, key=str.casefold)


def source_in(row) -> str:
    """The torrent folder the scan found for the album ("" when none)."""
    cands = json.loads(row["candidates"] or "[]")
    return (cands[0].get("source") or "") if cands else ""


def at(folder: str, source: str, rel: str) -> str:
    """inside() the album's folder, or the torrent folder for a SOURCE path."""
    if rel.startswith(SOURCE):
        if not source:
            raise Refused("outside-folder", "the album has no torrent folder its files are seeded from", 403)
        return inside(source, rel[len(SOURCE) :])
    return inside(folder, rel)


def inside(folder: str, rel: str) -> str:
    """The real path of `rel` under the folder; Refused when it leads out of
    it (a `..`, a symlink out) or is not an image file."""
    try:
        root = os.path.realpath(folder)
        target = os.path.realpath(os.path.join(root, rel))
    except ValueError:
        raise Refused("outside-folder", "not a path in the album's folder", 400) from None
    if not folder or target == root or os.path.commonpath([root, target]) != root:
        raise Refused("outside-folder", "not a file in the album's folder", 403)
    if ext_of(target) not in IMAGE_EXTS:
        raise Refused("not-an-image", "only image files are served", 403)
    if not os.path.isfile(target):
        raise Refused("no-such-file", "no such file", 404)
    return target


# --- what is odd, and what may replace it ----------------------------------------------


def current_of(a: dict, caa: dict | None = None, web: dict | None = None,
               source: tuple[str, str] | None = None) -> dict:  # fmt: skip
    c = {"kind": "current", "album": a["album"], "albumartist": a["albumartist"], "mb_albumid": a["mb_albumid"],
         "mb_releasegroupid": a["mb_releasegroupid"], "artpath": a["artpath"], "path": "", "exists": False}  # fmt: skip
    if caa and caa.get("release") == a["mb_albumid"]:
        c["caa"] = caa
    if web and web.get("ids") == cover_lookup.ids_of(a):
        c["web"] = web
    if not (a["folder"] and os.path.isdir(a["folder"])):
        c["no_folder"] = True
    if source and os.path.isdir(source[0]):
        c["source"], c["source_own"] = source
    art = a["artpath"]
    if art and os.path.isfile(art):
        c["exists"] = True
        c.update(image_info(art))
        c["md5"] = md5_of(art)
        root = os.path.realpath(a["folder"]) if a["folder"] else ""
        if root and os.path.commonpath([root, os.path.realpath(art)]) == root:
            c["path"] = os.path.relpath(art, a["folder"])
    elif not c.get("no_folder"):
        # no cover file: what the files carry, which a music server shows instead
        first = next((p for p in a["items"] if os.path.isfile(p)), "")
        data = embedded_front(first) if first else None
        if data:
            c["embedded"] = {"file": os.path.relpath(first, a["folder"]), **bytes_info(data),
                             "md5": hashlib.md5(data).hexdigest()}  # fmt: skip
    return c


def problems_of(cur: dict, same: list[int]) -> list[dict]:
    if cur.get("no_folder"):  # nothing else about the cover matters until the rows are fixed
        return [{"code": "no-folder", "detail": "plan its removal from beets' database (no file is deleted)"}]
    out = []
    if not cur["exists"]:
        detail = "the file is gone" if cur["artpath"] else "none set"
        if cur.get("embedded"):
            detail = "only embedded in the files (a music server shows it), no cover file"
        out.append({"code": "no-cover", "detail": detail})
    elif cur.get("unreadable"):
        out.append({"code": "unreadable", "detail": cur.get("format") or ext_of(cur["artpath"])})
    else:
        r = ratio(cur)
        if r and not (SQUARE[0] <= r <= SQUARE[1]):
            out.append({"code": "non-square", "detail": f"{cur['width']}x{cur['height']}, {r:.2f}"})
    if cur["exists"] and cur["size"] > MAX_BYTES:
        out.append({"code": "oversize", "detail": f"{cur['size'] / 1e6:.1f} MB"})
    if same:
        out.append({"code": "same-image", "detail": "also on album " + ", ".join(str(i) for i in same[:10]),
                    "albums": same[:50]})  # fmt: skip
    caa = cur.get("caa") or {}
    if caa.get("front") is False:
        out.append({"code": "no-caa-front", "detail": "none for the release"
                    + ("; the release group has one" if caa.get("group_front") else "")})  # fmt: skip
    return out


def candidates_of(a: dict, cur: dict) -> list[dict]:
    """The current cover first, then what may replace it."""
    out = [cur]
    folder = a["folder"]

    def crops(rel: str, info: dict) -> None:
        r = ratio(info)
        if r and SLEEVE[0] <= r <= SLEEVE[1]:
            for side in ("left", "right"):
                x0, y0, x1, y1 = crop_box(info["width"], info["height"], side)
                out.append({"kind": "crop", "path": rel, "side": side, "width": x1 - x0, "height": y1 - y0})

    e = cur.get("embedded") or {}
    if e and not e.get("unreadable"):
        out.append({"kind": "embedded", **{k: e[k] for k in ("file", "size", "width", "height", "format")}})
    if cur.get("path") and not cur.get("unreadable"):
        crops(cur["path"], cur)
    for rel in local_images(folder)[:LOCAL_SHOWN]:
        if rel == cur.get("path"):
            continue
        info = image_info(os.path.join(folder, rel))
        c = {"kind": "local", "path": rel, **info}
        r = ratio(info)
        if r and (r > STRIP or r < 1 / STRIP):
            c["flag"] = "a narrow strip: a disc's edge or a spine, not a front"
        out.append(c)
        crops(rel, info)
    # the torrent's own scans, which the import did not link (read only, never changed)
    src = cur.get("source") or ""
    for rel in source_images(src, cur.get("source_own") or "")[:LOCAL_SHOWN]:
        info = image_info(os.path.join(src, rel))
        c = {"kind": "local", "path": SOURCE + rel, "source": True, **info}
        r = ratio(info)
        if r and (r > STRIP or r < 1 / STRIP):
            c["flag"] = "a narrow strip: a disc's edge or a spine, not a front"
        out.append(c)
        crops(SOURCE + rel, info)
    caa = cur.get("caa") or {}
    if UUID.fullmatch(a["mb_albumid"] or "") and caa.get("front") is not False:
        out.append({"kind": "caa-release", "url": f"{COVERARTARCHIVE}/release/{a['mb_albumid']}/front",
                    "checked": caa.get("front") is True})  # fmt: skip
    if UUID.fullmatch(a["mb_releasegroupid"] or "") and caa.get("group_front") is not False:
        out.append({"kind": "caa-group", "url": f"{COVERARTARCHIVE}/release-group/{a['mb_releasegroupid']}/front",
                    "checked": caa.get("group_front") is True})  # fmt: skip
    out += web_candidates(cur)
    return out


def web_candidates(cur: dict) -> list[dict]:
    return [{"kind": "web", **f} for f in (cur.get("web") or {}).get("found", [])]


def codes(problems: list[dict]) -> list[str]:
    return sorted({p["code"] for p in problems})


def store(conn, aid: int, folder: str, problems: list[dict], cands: list[dict]) -> bool:
    """The album's row, written when something changed (the version moves
    then). A decided album stays decided while no new problem shows."""
    row = conn.execute("SELECT * FROM covers WHERE album_id = ?", (aid,)).fetchone()
    p_json, c_json = json.dumps(problems, ensure_ascii=False), json.dumps(cands, ensure_ascii=False)
    fresh = "odd" if problems else "ok"
    if row is None:
        conn.execute(
            "INSERT INTO covers (album_id, path, problems, candidates, state, updated) VALUES (?, ?, ?, ?, ?, ?)",
            (aid, folder, p_json, c_json, fresh, db.now()),
        )
        return True
    state = fresh
    if row["state"] in DONE_STATES:
        seen = set(json.loads(row["decision"] or "{}").get("problems_at", []))
        if set(codes(problems)) <= seen:
            state = row["state"]
    if (row["path"], row["problems"], row["candidates"], row["state"]) == (folder, p_json, c_json, state):
        return False
    conn.execute(
        "UPDATE covers SET path = ?, problems = ?, candidates = ?, state = ?, version = version + 1, updated = ?"
        " WHERE album_id = ?",
        (folder, p_json, c_json, state, db.now(), aid),
    )
    return True


def stored(conn) -> dict[int, dict]:
    """The current cover as each row has it: md5, title, the CAA findings."""
    out = {}
    for r in conn.execute("SELECT album_id, candidates FROM covers WHERE state != 'gone'"):
        cands = json.loads(r["candidates"] or "[]")
        out[r["album_id"]] = cands[0] if cands else {}
    return out


def same_images(currents: dict[int, dict]) -> dict[int, list[int]]:
    """Albums whose cover file is the same (md5) as on albums of other titles."""
    by_md5: dict[str, list[tuple[int, str]]] = {}
    for aid, c in currents.items():
        if c.get("md5"):
            by_md5.setdefault(c["md5"], []).append((aid, (c.get("album") or "").strip().casefold()))
    out = {}
    for group in by_md5.values():
        for aid, title in group:
            others = sorted(o for o, t in group if o != aid and t != title)
            if others:
                out[aid] = others
    return out


def rescan_one(conn, settings, aid: int) -> None:
    """One album again (after an apply), against the others' stored md5s."""
    albums = albums_of(conn, settings, aid)
    if not albums:
        return
    a = albums[0]
    known = stored(conn)
    prev = known.get(aid) or {}
    src = (prev["source"], prev.get("source_own") or "") if prev.get("source") else None
    cur = current_of(a, prev.get("caa"), prev.get("web"), src)
    known[aid] = cur
    store(conn, aid, a["folder"], problems_of(cur, same_images(known).get(aid, [])), candidates_of(a, cur))


# --- covers-scan ---------------------------------------------------------------------------


def step_local(run: tasks.Run) -> dict:
    albums = albums_of(run.conn, run.settings)
    known = stored(run.conn)
    downloads = run.settings.downloads_dir
    index = downloads_dirs(downloads)
    currents = {}
    for n, a in enumerate(albums):
        if n % 50 == 0 and run.stopping():
            raise tasks.Interrupted()
        prev = known.get(a["id"]) or {}
        currents[a["id"]] = current_of(a, prev.get("caa"), prev.get("web"), source_of(a, index, downloads))
    if albums and all(c.get("no_folder") for c in currents.values()):
        raise tasks.Stopped("no album's folder is there: is the music share mounted?")
    same = same_images(currents)
    changed = odd = 0
    for a in albums:
        cur = currents[a["id"]]
        problems = problems_of(cur, same.get(a["id"], []))
        odd += bool(problems)
        changed += store(run.conn, a["id"], a["folder"], problems, candidates_of(a, cur))
    gone = drop_gone(run.conn, {a["id"] for a in albums})
    return {"albums": len(albums), "odd": odd, "changed": changed, "gone": gone}


def listed(conn) -> list[int]:
    return [r["album_id"] for r in conn.execute("SELECT album_id FROM covers WHERE state != 'gone'")]


def drop_gone(conn, ids: set[int]) -> int:
    """The rows of albums beets no longer has: gone."""
    gone = [i for i in listed(conn) if i not in ids]
    for i in gone:
        conn.execute(
            "UPDATE covers SET state = 'gone', version = version + 1, updated = ? WHERE album_id = ?", (db.now(), i)
        )
    return len(gone)


# --- covers-new ----------------------------------------------------------------------------


def unlisted(conn, albums: list[dict]) -> list[dict]:
    """The albums whose row is missing, or was made when the album had another
    folder, cover file, name or release."""
    names = ("album", "albumartist", "mb_albumid", "mb_releasegroupid", "artpath")
    rows = {}
    for r in conn.execute("SELECT album_id, path, candidates FROM covers WHERE state != 'gone'"):
        cur = (json.loads(r["candidates"] or "[]") or [{}])[0]
        rows[r["album_id"]] = (r["path"], *(cur.get(n) for n in names))
    return [a for a in albums if rows.get(a["id"]) != (a["folder"], *(a[n] for n in names))]


def step_new(run: tasks.Run) -> dict:
    base = str(run.settings.library_dir or "")
    if base and not os.path.isdir(base):
        raise tasks.Stopped("the library folder is not there: is the music share mounted?")
    albums = albums_of(run.conn, run.settings)
    todo = unlisted(run.conn, albums)
    known = stored(run.conn)
    ids = {a["id"] for a in albums}
    known = {i: c for i, c in known.items() if i in ids}
    downloads = run.settings.downloads_dir
    index = downloads_dirs(downloads) if any(linked(p) for a in todo for p in a["items"]) else {}
    odd = 0
    for a in todo:  # each row written at once: a run cut short goes on where it was
        if run.stopping():
            raise tasks.Interrupted()
        prev = known.get(a["id"]) or {}
        cur = known[a["id"]] = current_of(a, prev.get("caa"), prev.get("web"), source_of(a, index, downloads))
        problems = problems_of(cur, same_images(known).get(a["id"], []))
        odd += bool(problems)
        store(run.conn, a["id"], a["folder"], problems, candidates_of(a, cur))
    return {"albums": len(todo), "odd": odd, "gone": drop_gone(run.conn, ids)}


def linked(path: str) -> bool:
    try:
        return os.stat(path).st_nlink > 1
    except OSError:
        return False


def queue_new(conn, settings, who: str = "") -> int | None:
    """A covers-new task when beets has albums the page does not show as they
    are, or the page has some that beets has not. Not before the first
    covers-scan, nor while one of the two is open."""
    path, base = settings.beets_library, str(settings.library_dir or "")
    if not path or not Path(path).is_file() or (base and not os.path.isdir(base)):
        return None
    have = set(listed(conn))
    if (
        not have
        or conn.execute(
            "SELECT 1 FROM tasks WHERE kind IN (?, ?) AND state IN ('queued', 'running')", (SCAN, NEW)
        ).fetchone()
    ):
        return None
    last = conn.execute("SELECT state, updated FROM tasks WHERE kind = ? ORDER BY id DESC LIMIT 1", (NEW,)).fetchone()
    if last and last["state"] != "done":
        if datetime.now(UTC) - datetime.fromisoformat(last["updated"]) < timedelta(hours=NEW_AGAIN_HOURS):
            return None
    albums = albums_of(conn, settings)
    if not unlisted(conn, albums) and have <= {a["id"] for a in albums}:
        return None
    return tasks.enqueue(conn, NEW, {}, who=who)


tasks.kind(NEW, [("new", step_new)])


# --- covers-scan, the archive ---------------------------------------------------------------


def client_for(settings):
    from .identify.task import client_for as shared

    return shared(settings)


def step_caa(run: tasks.Run) -> dict:
    """With `caa: true`: whether the Cover Art Archive has a front for each
    release (and, when not, for its release group)."""
    if not run.args.get("caa"):
        return {"skipped": "caa not asked"}
    client = client_for(run.settings)
    asked = missing = errors = 0
    rows = run.conn.execute("SELECT album_id, problems, candidates FROM covers WHERE state != 'gone'").fetchall()
    for r in rows:
        if run.stopping():
            raise tasks.Interrupted()
        cands = json.loads(r["candidates"] or "[]")
        if not cands:
            continue
        cur = cands[0]
        if cur.get("no_folder"):
            continue
        rid, gid = cur.get("mb_albumid") or "", cur.get("mb_releasegroupid") or ""
        if not UUID.fullmatch(rid) or (cur.get("caa") or {}).get("release") == rid:
            continue
        try:
            front = client.exists(f"{COVERARTARCHIVE}/release/{rid}/front")
            group = None
            if not front and UUID.fullmatch(gid):
                group = client.exists(f"{COVERARTARCHIVE}/release-group/{gid}/front")
        except NetError as e:
            errors += 1
            log.warning("caa %s: %s", rid, e)
            if errors >= CAA_ERRORS:
                raise tasks.Stopped(f"the Cover Art Archive does not answer ({e}); resume to go on") from None
            continue
        errors = 0
        asked += 1
        missing += not front
        cur["caa"] = {"release": rid, "front": front, "group_front": group}
        problems = [p for p in json.loads(r["problems"] or "[]") if p["code"] != "no-caa-front"]
        problems += [p for p in problems_of(cur, []) if p["code"] == "no-caa-front"]
        cands = [c for c in cands if not (c["kind"] == "caa-release" and front is False)]
        cands = [c for c in cands if not (c["kind"] == "caa-group" and group is False)]
        for c in cands:
            if c["kind"] == "caa-release":
                c["checked"] = True
            if c["kind"] == "caa-group" and group:
                c["checked"] = True
        folder = run.conn.execute("SELECT path FROM covers WHERE album_id = ?", (r["album_id"],)).fetchone()["path"]
        store(run.conn, r["album_id"], folder, problems, cands)
    return {"asked": asked, "no_front": missing, "requests": client.requests, "cached": client.cached}


tasks.kind(SCAN, [("local", step_local), ("caa", step_caa)])


# --- covers-lookup -------------------------------------------------------------------------


def web_path(settings, url: str) -> str:
    return os.path.join(str(settings.data_dir), "cover-web", hashlib.sha1(url.encode()).hexdigest())


def web_image(settings, url: str, client=None) -> bytes:
    """A found image's bytes, fetched once (no redirect followed) and kept
    in <data>/cover-web; b"" when it is not there. Only the lookup's hosts."""
    if not cover_lookup.allowed(url):
        raise Refused("bad-url", "not an image host the lookup uses", 422)
    path = web_path(settings, url)
    if os.path.exists(path):
        with open(path, "rb") as fh:
            return fh.read()
    data = (client or client_for(settings)).get_bytes(url, FETCH_LIMIT, follow=False) or b""
    if data:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.{os.getpid()}.part"
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
    return data


def step_lookup(run: tasks.Run) -> dict:
    """The odd albums (or `album_id`) looked up by their ids. An album whose
    ids were looked up before is skipped in a run over all; one whose
    sources did not answer is asked again next time. Five albums in a row
    with a source not answering stop the task (resume to go on)."""
    s, only = run.settings, run.args.get("album_id")
    if only is not None:
        rows = run.conn.execute("SELECT * FROM covers WHERE album_id = ?", (int(only),)).fetchall()
    else:
        rows = run.conn.execute("SELECT * FROM covers WHERE state = 'odd' ORDER BY album_id").fetchall()
    albums = {a["id"]: a for a in albums_of(run.conn, s, int(only) if only is not None else None)}
    client = client_for(s)
    client.intervals.update(cover_lookup.INTERVALS)
    asked = found = skipped = errors = 0
    for r in rows:
        if run.stopping():
            raise tasks.Interrupted()
        a, problems = albums.get(r["album_id"]), json.loads(r["problems"] or "[]")
        if a is None or "no-folder" in codes(problems):
            continue
        cands = json.loads(r["candidates"] or "[]")
        cur = cands[0] if cands else {}
        ids = cover_lookup.ids_of(a)
        if only is None and (cur.get("web") or {}).get("ids") == ids:
            skipped += 1
            continue
        hits, failed = cover_lookup.lookup(client, a, bool(client.discogs_token))
        errors = errors + 1 if failed else 0
        if errors >= CAA_ERRORS:
            raise tasks.Stopped(f"a source does not answer ({failed[0]}); resume to go on")
        kept = []
        for h in hits:
            try:
                data = web_image(s, h["url"], client)
            except (NetError, Refused) as e:
                log.warning("cover image %s: %s", h["source"], e)
                continue
            if data:
                info = image_info(web_path(s, h["url"]))
                if not info.get("unreadable"):
                    kept.append({**h, "width": info["width"], "height": info["height"], "size": info["size"]})
        asked += 1
        found += bool(kept)
        if failed and not kept:
            continue  # nothing stored: asked again next time
        cur["web"] = {"ids": ids, "found": kept, "at": db.now()}
        cands = [cur, *(c for c in cands[1:] if c.get("kind") != "web"), *web_candidates(cur)]
        store(run.conn, r["album_id"], r["path"], problems, cands)
    return {"asked": asked, "found": found, "skipped": skipped, "requests": client.requests, "cached": client.cached}


tasks.kind(LOOKUP, [("lookup", step_lookup)])


# --- cover-apply ---------------------------------------------------------------------------


def check_url(url: str) -> None:
    """A pasted URL: http(s), on a host that resolves to public addresses
    only (the worker must not be sent into the cluster's own network)."""
    u = urlsplit(url or "")
    if u.scheme not in ("http", "https") or not u.hostname:
        raise Refused("bad-url", "an http or https URL", 422)
    try:
        infos = socket.getaddrinfo(u.hostname, u.port or (443 if u.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError):
        raise Refused("bad-url", "the URL's host does not resolve", 422) from None
    if not infos or any(not ipaddress.ip_address(i[4][0].split("%")[0]).is_global for i in infos):
        raise Refused("url-not-public", "the URL's host is not a public address", 422)


def turn_of(choice: dict) -> int:
    try:
        turn = int(choice.get("turn") or 0)
    except (TypeError, ValueError):
        turn = -1
    if turn not in TURNS:
        raise Refused("bad-turn", "turn is 0, 90, 180 or 270 (degrees clockwise)", 422)
    return turn


def turned(im, turn: int):
    """The image turned `turn` degrees clockwise."""
    from PIL import Image

    if not turn:
        return im
    return im.transpose({90: Image.Transpose.ROTATE_270, 180: Image.Transpose.ROTATE_180,
                         270: Image.Transpose.ROTATE_90}[turn])  # fmt: skip


def check_box(box) -> list[int]:
    """A box a person drew: [x0, y0, x1, y1] in the image's pixels (as
    shown, its EXIF orientation applied), BOX_MIN a side at least, square or
    of any shape up to BOX_RATIO (a front that is not square). Whether it
    fits the image is checked when the image is read."""
    try:
        x0, y0, x1, y1 = (int(v) for v in box)
    except (TypeError, ValueError):
        raise Refused("bad-box", "box is [x0, y0, x1, y1], whole pixels", 422) from None
    w, h = x1 - x0, y1 - y0
    if min(x0, y0) < 0 or min(w, h) < BOX_MIN:
        raise Refused("bad-box", f"a square of at least {BOX_MIN} px a side, inside the image", 422)
    if max(w, h) / min(w, h) > BOX_RATIO:
        raise Refused("bad-box", f"the box is longer than {BOX_RATIO:g}:1", 422)
    return [x0, y0, x1, y1]


def normalise_choice(row, choice: dict) -> dict:
    """The choice as the task takes it; Refused when it cannot be applied."""
    kind = (choice or {}).get("kind")
    if kind not in CHOICES:
        raise Refused("bad-choice", f"kind is one of {', '.join(CHOICES)}", 422)
    if "no-folder" in codes(json.loads(row["problems"] or "[]")):
        raise Refused("no-folder", "the album's folder is not there: plan its removal from beets instead", 409)
    cands = json.loads(row["candidates"] or "[]")
    cur = cands[0] if cands else {}
    out = {"kind": kind}
    if kind in ("local", "crop"):
        rel = str(choice.get("path") or "")
        at(row["path"], source_in(row), rel)
        if set_aside(rel):
            raise Refused("set-aside", "that image was set aside as not this album's front", 409)
        turn = turn_of(choice)
        if kind == "local" and rel == cur.get("path") and not turn:
            raise Refused("is-the-cover", "that image is the cover already")
        out["path"] = rel
        if turn:
            out["turn"] = turn
        if kind == "crop" and choice.get("box") is not None:
            out["box"] = check_box(choice["box"])
        elif kind == "crop":
            side = choice.get("side") or "left"
            if side not in ("left", "right"):
                raise Refused("bad-choice", "side is left or right", 422)
            out["side"] = side
    elif kind == "join":
        paths = choice.get("paths")
        if not isinstance(paths, list) or len(paths) != 2 or not all(isinstance(x, str) and x for x in paths):
            raise Refused("bad-choice", "paths: the two images to join", 422)
        if paths[0] == paths[1]:
            raise Refused("bad-choice", "two different images are joined", 422)
        for rel in paths:
            at(row["path"], source_in(row), rel)
            if set_aside(rel):
                raise Refused("set-aside", "that image was set aside as not this album's front", 409)
        if choice.get("box") is None:
            raise Refused("bad-box", "a join needs the square drawn on the joined image", 422)
        out["paths"] = list(paths)
        out["box"] = check_box(choice["box"])
    elif kind == "shrink":
        rel = cur.get("path") or ""
        if not cur.get("exists") or not rel or cur.get("unreadable"):
            raise Refused("no-cover", "the album has no cover in its folder that can be read", 409)
        if (cur.get("size") or 0) <= MAX_BYTES:
            raise Refused("fits", f"the cover is {cur.get('size', 0) / 1e6:.1f} MB: it fits already", 409)
        inside(row["path"], rel)
        out["path"] = rel
    elif kind == "embedded":
        e = cur.get("embedded") or {}
        if not e or e.get("unreadable"):
            raise Refused("no-embedded", "the album's files carry no cover that can be read", 409)
        out["file"] = e["file"]
    elif kind in ("caa-release", "caa-group"):
        mbid = cur.get("mb_albumid" if kind == "caa-release" else "mb_releasegroupid") or ""
        if not UUID.fullmatch(mbid):
            raise Refused("no-release", "the album has no MusicBrainz id for that", 409)
        out["mbid"] = mbid
    elif kind == "web":
        url = str(choice.get("url") or "")
        hit = next((c for c in cands[1:] if c.get("kind") == "web" and c.get("url") == url), None)
        if hit is None or not cover_lookup.allowed(url):
            raise Refused("not-found", "that image is not one the album's lookup found: look it up again", 409)
        out.update(url=url, source=hit.get("source", ""))
    elif kind == "url":
        check_url(str(choice.get("url") or ""))
        out["url"] = str(choice["url"])
    return out


def fetch(settings, url: str, follow: bool = True) -> bytes:
    try:
        data = client_for(settings).get_bytes(url, FETCH_LIMIT, follow=follow)
    except NetError as e:
        raise tasks.Stopped(f"the image could not be fetched: {e}") from None
    if not data:
        raise tasks.Stopped("nothing at that address (404)")
    return data


def prepare(data: bytes, side: str | None = None, box: list[int] | None = None, turn: int = 0) -> bytes:
    """The bytes written as cover.jpg: a JPEG of at most MAX_PX a side
    (quality QUALITY); a JPEG that fits as it is is kept byte for byte. A
    turn comes first (after the EXIF orientation), then the crop: a box is
    in the turned image's pixels, as the page shows it."""
    from PIL import Image, ImageOps

    try:
        im = Image.open(io.BytesIO(data))
        im.load()
    except Exception as e:  # noqa: BLE001
        raise tasks.Stopped(f"not an image that can be read ({type(e).__name__})") from None
    oriented = im.getexif().get(0x0112, 1) not in (0, 1)  # an EXIF orientation to apply
    if (not side and not box and not turn and im.format == "JPEG" and not oriented and max(im.size) <= MAX_PX
            and len(data) <= MAX_BYTES and im.mode in ("RGB", "L")):  # fmt: skip
        return data
    if oriented:
        im = ImageOps.exif_transpose(im)
    im = turned(im, turn)
    if side:
        im = im.crop(crop_box(im.size[0], im.size[1], side))
    elif box:
        im = cut(im, box)
    return encode(im)


def is_square(data: bytes) -> bool:
    from PIL import Image

    with Image.open(io.BytesIO(data)) as im:
        return SQUARE[0] <= im.size[0] / im.size[1] <= SQUARE[1]


def cut(im, box: list[int]):
    """The square cut from the image. One a few pixels past the right or
    bottom edge (the page's rounding) is moved back inside, its size kept;
    one further out stops the apply."""
    w, h = im.size
    over_x, over_y = box[2] - w, box[3] - h
    if 0 < max(over_x, over_y) <= NUDGE and box[2] - box[0] <= w and box[3] - box[1] <= h:
        dx, dy = max(0, over_x), max(0, over_y)
        box = [box[0] - dx, box[1] - dy, box[2] - dx, box[3] - dy]
    if box[2] > w or box[3] > h:
        raise tasks.Stopped(f"the square {box} is outside the image ({w}x{h}): nothing changed")
    return im.crop(tuple(box))


def encode(im) -> bytes:
    im = im.convert("RGB")
    if max(im.size) > MAX_PX:
        im.thumbnail((MAX_PX, MAX_PX))
    out = io.BytesIO()
    im.save(out, "JPEG", quality=QUALITY)
    return out.getvalue()


def new_image(settings, folder: str, choice: dict, source: str = "") -> bytes | None:
    kind = choice["kind"]
    if kind == "clear":
        return None
    if kind in ("local", "crop", "shrink"):
        with open(at(folder, source, choice["path"]), "rb") as fh:
            data = mended(fh.read())  # what the page showed; a download cut short is still refused
        if kind == "shrink":
            out = prepare(data)
            if len(out) > MAX_BYTES:
                raise tasks.Stopped(f"re-saved, it is still {len(out) / 1e6:.1f} MB: nothing changed")
            return out
        if kind == "crop":
            return prepare(data, choice.get("side"), choice.get("box"), choice.get("turn") or 0)
        return prepare(data, turn=choice.get("turn") or 0)
    if kind == "embedded":
        p = audio_inside(folder, choice["file"])
        data = embedded_front(p) if p else None
        if not data:
            raise tasks.Stopped("the album's file carries no cover any more: scan again")
        return prepare(mended(data))
    if kind == "join":
        from . import join  # numpy: loaded only when a join is asked for

        a, b = (at(folder, source, x) for x in choice["paths"])
        try:
            p = join.plan(a, b)
        except join.NoJoin as e:
            raise tasks.Stopped(f"{e}: nothing changed") from None
        return encode(cut(join.joined(a, b, p), choice["box"]))
    if kind == "caa-release":
        return prepare(fetch(settings, f"{COVERARTARCHIVE}/release/{choice['mbid']}/front"))
    if kind == "caa-group":
        return prepare(fetch(settings, f"{COVERARTARCHIVE}/release-group/{choice['mbid']}/front"))
    if kind == "web":
        try:
            data = web_image(settings, choice["url"])
        except NetError as e:
            raise tasks.Stopped(f"the image could not be fetched: {e}") from None
        if not data:
            raise tasks.Stopped("the image is not there any more: look the album up again")
        return prepare(data)
    check_url(choice["url"])
    # a pasted URL: its host was checked, so no redirect elsewhere is followed
    return prepare(fetch(settings, choice["url"], follow=False))


def keep_old(path: str, folder: str, why: str) -> str:
    """The old cover into the folder's artwork/ as "<name> (<why>, was the
    cover)<ext>", numbered when that name is taken; its new path."""
    art = next((os.path.join(folder, d) for d in sorted(os.listdir(folder))
                if d.casefold() == "artwork" and os.path.isdir(os.path.join(folder, d))), None)  # fmt: skip
    if art is None:
        art = os.path.join(folder, "artwork")
        os.makedirs(art, exist_ok=True)
    base, ext = os.path.splitext(os.path.basename(path))
    dst = os.path.join(art, f"{base} ({why}, was the cover){ext}")
    n = 2
    while os.path.lexists(dst):
        dst = os.path.join(art, f"{base} ({why}, was the cover) {n}{ext}")
        n += 1
    os.rename(path, dst)
    return dst


def set_picture(path: str, data: bytes | None) -> None:
    """The file's embedded images replaced by this one front cover (none:
    every embedded image goes). Use through `write.guarded`."""
    from mediafile import Image, ImageType, MediaFile

    m = MediaFile(path)
    m.images = [Image(data=data, desc="", type=ImageType.front)] if data else []
    m.save()


def beets_db_of(settings) -> str:
    """The library.db beets runs against with these settings ("" when none)."""
    if settings.beets_config_dir:
        return str(settings.beets_library or "")
    return os.path.join(str(settings.beets_dir), "library.db") if settings.beets_dir else ""


def sync_artpath(settings, aid: int, new: str | None) -> str:
    """beets' artpath for the album set to the new cover (or emptied), by
    `beet modify` (nothing moved, nothing written to the files)."""
    have = beets_db_of(settings)
    if not have or not settings.beets_library or os.path.realpath(have) != os.path.realpath(settings.beets_library):
        return "not updated: beets runs against another database than the one read"
    try:
        from .pipeline import make_beets

        beets = make_beets(settings, str(settings.music_root or ""))
        r = beets.run(["modify", "-a", "-y", "-M", "-W", f"id:{aid}", f"artpath={new}" if new else "artpath!"],
                      timeout=600)  # fmt: skip
    except Exception as e:  # noqa: BLE001 -- the cover is applied; beets' note is a finding
        return f"not updated: {type(e).__name__}"
    return "updated" if r.returncode == 0 else f"not updated: beet modify exited {r.returncode}"


def record(conn, aid: int, decision: dict, state: str | None) -> None:
    row = conn.execute("SELECT problems FROM covers WHERE album_id = ?", (aid,)).fetchone()
    if row is not None:
        decision.setdefault("problems_at", codes(json.loads(row["problems"] or "[]")))
    sql = "UPDATE covers SET decision = ?, version = version + 1, updated = ?" + (", state = ?" if state else "")
    params = [json.dumps(decision, ensure_ascii=False), db.now()] + ([state] if state else [])
    conn.execute(sql + " WHERE album_id = ?", (*params, aid))


def keep(conn, aid: int, who: str, task_id: int | None = None) -> None:
    """The current cover is fine: the album leaves the odd ones until a new
    problem shows."""
    record(conn, aid, {"choice": {"kind": "keep"}, "who": who, "at": db.now(), "task": task_id}, "kept")
    tasks.event(conn, "cover kept", who, task_id, album_id=aid)


def _setup(run: tasks.Run, first: str) -> None:
    from .pipeline import Locked, lock, work_dir

    if run.args.get("choice", {}).get("kind") == "keep":
        return
    try:
        run.ctx["lock"] = lock(work_dir(run.settings), "covers", holder=f"task:{run.id}")
    except Locked as e:
        raise tasks.Stopped(str(e)) from None


def _teardown(run: tasks.Run, outcome: str, step: str, note: str) -> None:
    lk = run.ctx.get("lock")
    if lk and outcome != "interrupted":
        from .pipeline import lock_holder

        if lock_holder(os.path.dirname(lk)).split("\t")[1:2] == [f"task:{run.id}"]:
            os.unlink(lk)
    if outcome in ("stopped", "failed"):
        aid = int(run.args["album_id"])
        record(run.conn, aid, {"choice": run.args.get("choice"), "who": run.task["who"], "at": db.now(),
                               "task": run.id, "outcome": outcome, "note": note[:1000]}, None)  # fmt: skip


def seeded_count(settings, paths: list[str]) -> int | None:
    """How many of these files the torrent client still seeds: their inode
    is under the downloads folder (None when no downloads folder is set)."""
    if not settings.downloads_dir or not os.path.isdir(settings.downloads_dir):
        return None
    from .links import shared

    seeded = shared(str(settings.downloads_dir))
    return sum((st.st_dev, st.st_ino) in seeded for st in map(os.stat, paths))


def step_apply(run: tasks.Run) -> dict:
    s, aid, who = run.settings, int(run.args["album_id"]), run.task["who"]
    choice = run.args.get("choice") or {}
    if choice.get("kind") == "keep":
        keep(run.conn, aid, who, run.id)
        return {"kept": True}
    albums = albums_of(run.conn, s, aid)
    if not albums:
        raise tasks.Stopped(f"album {aid} is not in beets' library")
    a = albums[0]
    folder = a["folder"]
    if not folder or not os.path.isdir(folder):
        raise tasks.Stopped(f"the album's folder is not there: {folder}")
    # a disc in one file is never written to: its cover is the file beside it
    audio = [] if a.get("whole") else [p for p in a["items"] if os.path.isfile(p)]
    # a hard-linked file is left as it is: its other name may be a seeding torrent's data
    linked = [p for p in audio if os.stat(p).st_nlink > 1]
    row = run.conn.execute("SELECT candidates FROM covers WHERE album_id = ?", (aid,)).fetchone()
    data = new_image(s, folder, choice, source_in(row) if row else "")
    old = a["artpath"] if a["artpath"] and os.path.isfile(a["artpath"]) else ""
    jpg_here = old and ext_of(old) in ("jpg", "jpeg") and os.path.dirname(old) == folder
    target = old if jpg_here else os.path.join(folder, "cover.jpg")
    moving = [old] if old else []
    if data is None:
        # no cover left that a music server would take: the cover-named images at the top go too
        moving += [os.path.join(folder, n) for n in sorted(os.listdir(folder))
                   if COVER_NAMES.match(n) and os.path.isfile(os.path.join(folder, n))]  # fmt: skip
    elif os.path.lexists(target):
        moving.append(target)
    why = "cleared" if data is None else "replaced"
    part = os.path.join(folder, ".cover.yamlo-part")
    kept = []
    try:
        if data is not None:
            with open(part, "wb") as fh:
                fh.write(data)
        for p in dict.fromkeys(moving):
            if os.path.lexists(p):
                kept.append(keep_old(p, folder, why))
        if data is not None:
            os.replace(part, target)
    finally:
        if os.path.exists(part):
            os.remove(part)
    new_art = target if data is not None else None

    def logit(ev: dict) -> None:
        tasks.event(run.conn, "write", who, run.id, op="cover", path=ev["path"], hash=ev["hash"], album_id=aid)

    written, refused, failed = 0, [], []
    # the files' own cover written out as cover.jpg: they carry it already
    for p in audio if choice.get("kind") != "embedded" else []:
        if p in linked:
            continue
        try:
            write.guarded(p, lambda f: set_picture(f, data), logit)
            written += 1
        except write.WriteRefused as e:
            refused.append({"file": os.path.basename(p), "rule": str(e)})
        except Exception as e:  # noqa: BLE001 -- one file's failure is recorded, the others go on
            failed.append({"file": os.path.basename(p), "error": type(e).__name__})
    beets_note = "unchanged" if a.get("whole") or new_art == (old or None) else sync_artpath(s, aid, new_art)
    result = {"cover": new_art, "bytes": len(data) if data else 0, "kept_as": kept, "files": len(audio),
              "embedded": written, "refused": refused, "failed": failed, "beets_artpath": beets_note}  # fmt: skip
    if linked and choice.get("kind") != "embedded":
        result["not_embedded"] = {"files": len(linked), "why": "hard-linked", "seeded": seeded_count(s, linked)}
    state = "applied" if not refused and not failed else "partial"
    before = run.conn.execute("SELECT problems FROM covers WHERE album_id = ?", (aid,)).fetchone()
    seen = codes(json.loads(before["problems"] or "[]")) if before else []
    if data is None:
        seen = sorted({*seen, "no-cover"})  # a person cleared it: no cover is what was asked for
    elif not is_square(data):
        seen = sorted({*seen, "non-square"})  # a person chose this shape
    record(run.conn, aid, {"choice": choice, "who": who, "at": db.now(), "task": run.id, "outcome": state,
                           "result": result, "problems_at": seen}, state)  # fmt: skip
    tasks.event(run.conn, "cover applied", who, run.id, album_id=aid, kind=choice.get("kind"), state=state,
                embedded=written, refused=len(refused), failed=len(failed))  # fmt: skip
    rescan_one(run.conn, s, aid)
    return result


tasks.kind(APPLY, [("apply", step_apply)], setup=_setup, teardown=_teardown)


def queue_apply(conn, aid: int, choice: dict, who: str, version: int | None = None) -> int:
    if conn.execute(
        f"SELECT 1 FROM tasks WHERE kind = '{APPLY}' AND state IN ('queued', 'running')"
        " AND json_extract(args, '$.album_id') = ?",
        (aid,),
    ).fetchone():
        raise Refused("task-open", f"a cover apply for album {aid} is queued already")
    return tasks.enqueue(conn, APPLY, {"album_id": aid, "choice": choice, "version": version}, who=who)


# --- the bulk fix: a rip's own front, where its name says so ---------------------------------

# an image named as the front ("front", "cover", "folder", "f", maybe numbered),
# never a disc, back, inlay or an old cover kept in artwork/ ("cover (was ...)")
FRONT_NAME = re.compile(r"^(front|cover|folder|f)([ ._-]*\d{1,2})?$")
BULK_FIXES = ("no-cover", "non-square", "oversize")
BULK_MIN_PX = 300


def front_of(row) -> dict | None:
    """The rip's own front for an odd album with no cover or a non-square
    one: a square, readable image named as the front, at least BULK_MIN_PX a
    side; front before cover before folder before f, `artwork/` first, then
    the largest. For a square cover too big for a music server: the cover
    itself, shrunk. None when there is neither."""
    found = codes(json.loads(row["problems"] or "[]"))
    if row["state"] != "odd" or not set(found) & set(BULK_FIXES):
        return None
    cands = json.loads(row["candidates"] or "[]")
    cur = cands[0] if cands else {}
    if "oversize" in found and not {"no-cover", "non-square", "unreadable"} & set(found):
        if cur.get("path") and cur.get("width") and cur.get("height"):
            return {"kind": "shrink", "path": cur["path"], "width": cur["width"], "height": cur["height"]}
        return None
    order = ("front", "cover", "folder", "f")
    hits = []
    for c in cands[1:]:
        if c.get("kind") != "local" or c.get("flag") or c.get("path") == cur.get("path"):
            continue
        w, h = c.get("width") or 0, c.get("height") or 0
        m = FRONT_NAME.match(os.path.splitext(os.path.basename(c.get("path", "")))[0].lower())
        if not m or min(w, h) < BULK_MIN_PX or not SQUARE[0] <= w / h <= SQUARE[1]:
            continue
        hits.append((order.index(m.group(1)), not c["path"].startswith("artwork/"), -w * h, c["path"], c))
    if not hits:
        return None
    c = min(hits)[-1]
    return {"kind": "local", "path": c["path"], "width": c["width"], "height": c["height"]}


def bulk_plan(conn) -> list[dict]:
    """Every odd album front_of() has an image for, with the row's version."""
    out = []
    for r in conn.execute("SELECT * FROM covers WHERE state = 'odd' ORDER BY album_id").fetchall():
        pick = front_of(r)
        if pick is None:
            continue
        cands = json.loads(r["candidates"] or "[]")
        cur = cands[0] if cands else {}
        out.append({"album_id": r["album_id"], "version": r["version"], "folder": r["path"],
                    "album": cur.get("album", ""), "albumartist": cur.get("albumartist", ""),
                    "problems": codes(json.loads(r["problems"] or "[]")), "current": cur.get("path") or "",
                    "current_size": [cur.get("width"), cur.get("height")],
                    "current_mb": round((cur.get("size") or 0) / 1e6, 1), "pick": pick})  # fmt: skip
    return out


def bulk_run(conn, items: list[dict], who: str) -> dict:
    """Queue a cover-apply for each {album_id, version, path} a person kept
    ticked: only when the row has not changed since the plan and front_of()
    still picks that image. The rest are skipped, each with why."""
    queued, skipped = [], []
    for it in items:
        aid = int(it.get("album_id") or 0)
        r = conn.execute("SELECT * FROM covers WHERE album_id = ?", (aid,)).fetchone()
        pick = front_of(r) if r is not None else None
        why = ("no such album" if r is None else
               "changed since the plan" if r["version"] != it.get("version") else
               "no front picked now" if pick is None or pick["path"] != it.get("path") else "")  # fmt: skip
        if not why:
            try:
                choice = normalise_choice(r, {"kind": pick["kind"], "path": pick["path"]})
                queued.append({"album_id": aid, "task": queue_apply(conn, aid, choice, who, r["version"])})
                continue
            except Refused as e:
                why = str(e)
        skipped.append({"album_id": aid, "why": why})
    return {"queued": queued, "skipped": skipped}


def applies(conn, hours: int = 24) -> dict:
    """Cover applies waiting or running, and those that ended in the last
    `hours`: {"counts": {state: n}, "items": [{album_id, task, state, note,
    who, updated}]}, newest first (for a page's progress)."""
    from datetime import UTC, datetime, timedelta

    since = (datetime.now(UTC) - timedelta(hours=hours)).isoformat(timespec="seconds")
    rows = conn.execute(
        f"SELECT id, state, note, error, who, updated, json_extract(args, '$.album_id') AS aid FROM tasks"
        f" WHERE kind = '{APPLY}' AND (state IN ('queued', 'running') OR updated >= ?) ORDER BY id DESC",
        (since,),
    ).fetchall()
    counts: dict[str, int] = {}
    items = []
    for r in rows:
        counts[r["state"]] = counts.get(r["state"], 0) + 1
        items.append({"album_id": r["aid"], "task": r["id"], "state": r["state"], "who": r["who"],
                      "note": (r["note"] or r["error"] or "")[:300], "updated": r["updated"]})  # fmt: skip
    return {"counts": counts, "items": items}


# --- an earlier tool's log -----------------------------------------------------------------


def import_fixed(conn, path: str, apply: bool = False, who: str = "") -> dict:
    """An earlier tool's fixed.tsv (at, album_id, album, old_cover, kept_as,
    new_cover, result) as decisions on the albums' rows. A row that has a
    later decision of its own keeps it."""
    counts = {"rows": 0, "new": 0, "updated": 0, "skipped": 0}
    with open(path, encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh, delimiter="\t"))
    for r in rows:
        counts["rows"] += 1
        try:
            aid = int(r.get("album_id") or "")
        except ValueError:
            counts["skipped"] += 1
            continue
        decision = {"choice": {"kind": "refetch"}, "source": "import", "who": who, "at": r.get("at") or "",
                    "outcome": "applied", "result": {"old_cover": r.get("old_cover") or "",
                                                     "kept_as": [r["kept_as"]] if r.get("kept_as") else [],
                                                     "cover": r.get("new_cover") or None,
                                                     "note": r.get("result") or ""}}  # fmt: skip
        row = conn.execute("SELECT decision FROM covers WHERE album_id = ?", (aid,)).fetchone()
        if row is not None:
            had = json.loads(row["decision"] or "{}")
            if had and had.get("source") != "import":
                counts["skipped"] += 1
                continue
        counts["new" if row is None else "updated"] += 1
        if not apply:
            continue
        if row is None:
            kept = r.get("kept_as") or ""
            folder = os.path.dirname(os.path.dirname(kept)) if kept else ""
            conn.execute(
                "INSERT INTO covers (album_id, path, state, updated) VALUES (?, ?, 'applied', ?)",
                (aid, folder, db.now()),
            )
        record(conn, aid, decision, "applied")
        tasks.event(conn, "cover imported", who, album_id=aid, at=decision["at"], note=decision["result"]["note"])
    return counts
