"""Split albums of the library whose disc images lie in the downloads: the
image with its cue sheet takes the place of the tracks.

  look   (task kind `swaps-look`) reads the disc images of the downloads,
         holds them against the library's albums, and keeps what fits in the
         table `swaps`. Reads only.
  swap   (delete kind `image-swap`, one album each) plans the tracks' delete.
         When a person runs it, the image goes into the library first, as a
         whole-disc album (wholes/file.py): a hard link, so the download is
         as it was. It is checked there, and only then the tracks go.

An album fits when each of its discs is one image that plays as tracks, in no
lower resolution, and

  sound    every track's audio is the image's at its place, to the bit
           (track 1 with or without its pregap); or
  number   the image is another rip of the same CD: the album's catalogue
           number is in its path, and the lengths are the same but for the
           few seconds by which rips and reissues set their marks.

Lengths alone say nothing: another pressing or a remaster has them too. Such
an album is left as it is.

The new album takes what the library says of the old one (names, release,
year), not what MusicBrainz says today, and its cover, scans and rip logs. A
run that was cut short is planned again: the album that is in already is
found by its source folder and not filed twice."""

import json
import os
import re
import shutil
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

from mutagen.flac import FLAC

from . import bring, db, deletes, doubles, navidrome, picks, tasks
from . import library_files as lf
from .normalise.cue import decode_cue
from .normalise.pcm import range_md5s
from .pipeline import work_dir
from .text import SKIP_DIRS, ext_of
from .wholes import file as filing
from .wholes import parts, store
from .wholes.parts import FRAMES

LOOK, KIND = "swaps-look", "image-swap"
FRAME = 1.5 / FRAMES  # seconds: the same mark, as two programs round it
OFF, LAST = 2.5, 6.0  # seconds a track, and the last one, may differ in another rip of the CD
NUMBER = 5  # letters and digits: a shorter catalogue number is in a path by chance
LOSSY = {"mp3"}  # images that play, and replace nothing
READERS = 3


def _key(text: str) -> str:
    return re.sub(r"[\W_]+", "", (text or "").casefold())


# --- the images of the downloads -------------------------------------------------------------------


def _stamp(folder: str, names: list[str]) -> str:
    st = [os.lstat(os.path.join(folder, n)) for n in names]
    return json.dumps([[n, s.st_size, s.st_mtime_ns] for n, s in zip(names, st, strict=True)])


def _folders(top: str):
    """(folder, its audio files and cue sheets) of each that holds both."""
    for dp, dns, fns in os.walk(top):
        dns[:] = sorted(d for d in dns if d not in SKIP_DIRS and not d.startswith((".", "@")))
        audio = parts.audio_names(fns)
        cues = [n for n in fns if ext_of(n) == "cue" and not n.startswith(".")]
        if audio and cues:
            yield dp, sorted([*audio, *cues])


def _read(folder: str) -> list[dict]:
    out = []
    for p in parts.images_in(folder):
        st = os.stat(p.paths[0])
        out.append({"path": p.paths[0], "size": st.st_size, "mtime": st.st_mtime_ns, "seconds": p.seconds,
                    "starts": p.starts, "rate": p.rate, "duration": p.duration, "titles": p.titles,
                    "performers": p.performers, "why": p.why})  # fmt: skip
    return out


def images(conn, top: str, stopping=lambda: False) -> list[dict]:
    """Every disc image under the downloads. A folder that did not change
    since the last look is not read again."""
    had = {r["folder"]: r for r in conn.execute("SELECT * FROM swap_folders")}
    out, seen = [], set()
    for folder, names in _folders(top):
        if stopping():
            raise tasks.Interrupted
        seen.add(folder)
        try:
            stamp, row = _stamp(folder, names), had.get(folder)
            if row is not None and row["stamp"] == stamp:
                out += json.loads(row["images"])
                continue
            got = _read(folder)
        except OSError:  # a client moved it meanwhile: the next look
            continue
        _keep(conn, folder, stamp, got)
        out += got
    conn.executemany("DELETE FROM swap_folders WHERE folder = ?", [(f,) for f in had if f not in seen])
    return out


def _keep(conn, folder: str, stamp: str, got: list[dict]) -> None:
    conn.execute("INSERT OR REPLACE INTO swap_folders (folder, stamp, images) VALUES (?, ?, ?)",
                 (folder, stamp, json.dumps(got, ensure_ascii=False)))  # fmt: skip


def _unchanged(image: dict) -> bool:
    try:
        st = os.stat(image["path"])
    except OSError:
        return False
    return (st.st_size, st.st_mtime_ns) == (image["size"], image["mtime"])


def _listen(image: dict) -> dict:
    """The image's own bits and sums, once; `why` when it cannot be decoded."""
    if "sums" not in image and not image["why"]:
        try:
            image["bits"], image["sums"], image["first"] = range_md5s(image["path"], image["starts"])
        except (RuntimeError, OSError, ValueError, LookupError) as e:
            image["why"] = f"it cannot be read to its end ({str(e)[:200]})"
    return image


# --- the library's albums ------------------------------------------------------------------------------


def _albums(lib) -> dict[int, dict]:
    """{album id: {"number", "discs": {disc: [its tracks, in order]}}}."""
    out: dict[int, dict] = {}
    with lib.transaction() as tx:
        for r in tx.query(
            "SELECT a.id, a.catalognum, i.disc, i.length, i.format, i.bitdepth, i.samplerate, i.path"
            " FROM items i JOIN albums a ON a.id = i.album_id ORDER BY a.id, i.disc, i.track, i.path"
        ):
            a = out.setdefault(r[0], {"number": _key(r[1]), "discs": defaultdict(list)})
            a["discs"][r[2] or 1].append({"seconds": r[3] or 0.0, "format": r[4], "bits": r[5] or 0,
                                          "rate": r[6] or 0, "path": r[7]})  # fmt: skip
    return out


def _off(tracks: list[dict], image: dict) -> list[float]:
    """By how much each track's length differs; track 1 may lack its pregap."""
    offs = [abs(t["seconds"] - s) for t, s in zip(tracks, image["seconds"], strict=True)]
    offs[0] = min(offs[0], abs(tracks[0]["seconds"] - image["seconds"][0] - image["starts"][0] / FRAMES))
    return offs


def _fits(tracks: list[dict], image: dict, number: str, top: str) -> tuple[bool, bool]:
    """(the very same marks, another rip of the same CD) by length and name."""
    offs = _off(tracks, image)
    named = len(number) >= NUMBER and number in _key(os.path.relpath(image["path"], top))
    return max(offs) <= FRAME, named and max([0.0, *offs[:-1]]) <= OFF and offs[-1] <= LAST


def _sound(track: dict, top: str) -> str:
    """The MD5 of a track's audio; "" for a lossy one."""
    path = track["path"] = _path(track["path"], top)
    if track["format"] == "FLAC":
        m = FLAC(path).info.md5_signature
        if m:
            return f"{m:032x}"
    if track["format"] not in doubles.LOSSLESS:
        return ""
    return range_md5s(path, [0])[2]


def _path(raw, top: str) -> str:
    p = os.fsdecode(raw)
    return p if os.path.isabs(p) else os.path.join(top, p)


def _same(tracks: list[dict], image: dict, top: str) -> bool:
    try:
        have = [_sound(t, top) for t in tracks]
    except (RuntimeError, OSError, ValueError, LookupError):
        return False
    return have[1:] == image["sums"][1:] and have[0] in (image["sums"][0], image["first"])


def choose(album: dict, near: dict[int, list[tuple[dict, bool, bool]]], top: str) -> tuple[str, list[dict]] | None:
    """("sound" or "number", an image for each disc) of an album, or None.
    `near`: for each disc (image, same marks, another rip)."""
    out, same = [], True
    for disc, tracks in sorted(album["discs"].items()):
        best = None
        for image, marks, rip in near.get(disc, ()):
            if image["path"] in [i["path"] for i in out] or _listen(image)["why"]:
                continue
            if any(t["bits"] > image["bits"] or t["rate"] > image["rate"] for t in tracks):
                continue
            sound = marks and _same(tracks, image, top)
            if sound or rip:
                rank = (not sound, not rip, sum(_off(tracks, image)), image["path"])
                best = min(best or (rank, image), (rank, image), key=lambda x: x[0])
        if best is None:
            return None
        same = same and not best[0][0]
        out.append(best[1])
    return ("sound" if same else "number"), out


def step_look(run: tasks.Run) -> dict:
    conn, s = run.conn, run.settings
    if not bring.configured(s):
        raise tasks.Stopped("no music root, work dir or downloads folder")
    down, top = bring.downloads(s), str(s.library_dir or "")
    found = images(conn, down, run.stopping)
    filed = set()
    for a in store.all_there(conn):
        for p in store.files(a):
            if os.path.exists(p):
                filed.add(os.stat(p).st_ino)
    like = defaultdict(list)
    for i in found:
        if not i["why"] and ext_of(i["path"]) not in LOSSY and _unchanged(i):
            if os.stat(i["path"]).st_ino not in filed:
                like[len(i["starts"])].append(i)
    lib = doubles.open_library(s)
    albums, near = _albums(lib), {}
    for aid, a in albums.items():
        got = {}
        for disc, tracks in a["discs"].items():
            fits = [(i, *_fits(tracks, i, a["number"], down)) for i in like[len(tracks)]]
            got[disc] = [x for x in fits if x[1] or x[2]]
            if not got[disc]:
                break
        else:
            near[aid] = got
    want = {i["path"]: i for got in near.values() for xs in got.values() for i, _, _ in xs}
    _hear(conn, [i for i in want.values() if "sums" not in i], found, run.stopping)
    rows, stay, known = _again(conn, lib), {}, owners(s)
    for aid, got in sorted(near.items()):
        if run.stopping():
            raise tasks.Interrupted
        if aid in rows or (by := choose(albums[aid], got, top)) is None:
            continue
        a = lib.get_album(aid)
        d = doubles.describe(a)
        unit = unit_of(s, d, known)
        if why := refusal(conn, d, top, unit):
            stay[why] = stay.get(why, 0) + 1
            continue
        rows[aid] = {"artist": d["albumartist"], "album": d["album"], "year": a.original_year or a.year or None,
                     "number": a.catalognum or "", "folder": d["dir"], "tracks": d["tracks"],
                     "formats": d["formats"], "bytes": sum(os.path.getsize(p) for p in d["paths"]), "same": by[0],
                     "unit": unit,
                     "images": [os.path.relpath(i["path"], down) for i in by[1]]}  # fmt: skip
    conn.execute("DELETE FROM swaps")
    conn.executemany("INSERT INTO swaps (album, data, updated) VALUES (?, ?, ?)",
                     [(aid, json.dumps(r, ensure_ascii=False), db.now()) for aid, r in rows.items()])  # fmt: skip
    kinds = [r["same"] for r in rows.values()]
    return {"images": len(found), "sound": kinds.count("sound"), "number": kinds.count("number"), "left_out": stay}


def _again(conn, lib) -> dict[int, dict]:
    """What the last look found and a run cut short has half done: the image
    is in the library, the tracks are too."""
    out = {}
    for r in conn.execute("SELECT * FROM swaps"):
        row, a = json.loads(r["data"]), lib.get_album(r["album"])
        if a is not None and a.items() and _in_already(conn, row["unit"]):
            out[r["album"]] = row
    return out


def _hear(conn, todo: list[dict], found: list[dict], stopping) -> None:
    """The sums of these images, each kept as soon as it is known."""
    by_folder = defaultdict(list)
    for i in found:
        by_folder[os.path.dirname(i["path"])].append(i)
    with ThreadPoolExecutor(READERS) as ex:
        for n in range(0, len(todo), READERS):
            if stopping():
                raise tasks.Interrupted
            for i in ex.map(_listen, todo[n : n + READERS]):
                folder = os.path.dirname(i["path"])
                conn.execute("UPDATE swap_folders SET images = ? WHERE folder = ?",
                             (json.dumps(by_folder[folder], ensure_ascii=False), folder))  # fmt: skip


tasks.kind(LOOK, [("look", step_look)])


def refusal(conn, d: dict, top: str, unit: str) -> str:
    """Why an album of beets (doubles.describe) stays as it is, or ""."""
    if d["intake"]:
        return "an intake copy"
    if not top or not picks.under(d["dir"], top) or os.path.normpath(d["dir"]) == os.path.normpath(top):
        return "not in a folder of its own under the library"
    if {os.path.normpath(p) for p in picks.audio_files(d["dir"])} != {os.path.normpath(p) for p in d["paths"]}:
        return "its folder does not hold exactly its files"
    if any(a["source"] != unit for a in store.by_release(conn, d["mbid"])):
        return "the library has its release as whole discs too"
    return ""


# --- the swap --------------------------------------------------------------------------------------------


def owners(settings) -> dict[str, str]:
    """{album folder of the library: the artist folder whose import filled
    it}, by the move logs."""
    work = work_dir(settings)
    return {os.path.dirname(m["to"]): m["log"] for m in navidrome.read_moves(work).values()
            if os.path.isdir(os.path.join(work, m["log"], "beets"))}  # fmt: skip


def unit_of(settings, d: dict, known: dict[str, str]) -> str:
    """Where the links to an album's images wait to be filed: in the inbox of
    the artist whose import brought the album (its logs take the new one's
    rows too), always under the same name, so a run cut short is known again.
    An undo of the filed album brings them back here."""
    artist = known.get(d["dir"]) or os.path.relpath(d["dir"], str(settings.library_dir)).split(os.sep)[0]
    return os.path.join(_waiting(settings), artist, f"{os.path.basename(d['dir'])} (disc image)")


def _waiting(settings) -> str:
    return str(settings.inbox_dir or work_dir(settings))


def _in_already(conn, unit: str) -> dict | None:
    a = store.of_source(conn, unit)
    return a if a and a["state"] == store.THERE else None


def _images_of(conn, settings, row: dict) -> list[dict]:
    """The row's images as the last look read them; Stopped when one of them
    is not there or not as it was."""
    down, out = bring.downloads(settings), []
    for rel in row["images"]:
        path = os.path.join(down, rel)
        r = conn.execute("SELECT images FROM swap_folders WHERE folder = ?", (os.path.dirname(path),)).fetchone()
        i = next((i for i in json.loads(r["images"]) if i["path"] == path), None) if r else None
        if i is None or "sums" not in i or not _unchanged(i):
            raise tasks.Stopped(f"the disc image is not as it was, look again: {rel}")
        out.append(i)
    return out


def plan(conn, settings, target: str) -> dict:
    top = str(settings.library_dir or "")
    r = conn.execute("SELECT data FROM swaps WHERE album = ?", (int(target),)).fetchone() if target.isdigit() else None
    lib = doubles.open_library(settings)
    a = lib.get_album(int(target)) if r else None
    if a is None or not a.items():
        raise tasks.Stopped(f"no album {target} with a disc image in the downloads: look again")
    row, d = json.loads(r["data"]), doubles.describe(a)
    unit = row["unit"]
    if why := refusal(conn, d, top, unit):
        raise tasks.Stopped(f"{d['albumartist']} - {d['album']}: {why}")
    by, same = _images_of(conn, settings, row), row["same"]
    if _in_already(conn, unit) is None:
        album, number = _albums(lib)[a.id], _key(a.catalognum)
        near = {}
        for (disc, tracks), i in zip(sorted(album["discs"].items()), by, strict=False):
            if len(tracks) == len(i["starts"]):
                near[disc] = [(i, *_fits(tracks, i, number, bring.downloads(settings)))]
        got = choose(album, near, top)
        if got is None or got[0] != same:
            raise tasks.Stopped(f"{d['albumartist']} - {d['album']}: not the tracks it had, look again")
    files, up = doubles._files(d["dir"]), d["dir"]
    dirs = {dp for dp, _, _ in os.walk(up)}
    while picks.under(up, top) and os.path.normpath(up) != os.path.normpath(top):
        dirs.add(up)  # goes only when empty
        up = os.path.dirname(up)
    says = "every track's sound is the image's, to the bit" if same == "sound" else (
        f"another rip of the same CD ({a.catalognum}): the sound is not the same to the bit")  # fmt: skip
    plays = ", ".join(row["images"])
    gb = sum(f["size"] for f in files) / 1e9
    return {"summary": f"{d['tracks']} tracks ({gb:.2f} GB) make way for {len(by)} disc image"
                       f"{'s' if len(by) > 1 else ''} of the downloads",
            "files": files, "dirs": sorted(dirs), "same": same, "unit": unit,
            "rows": [{"album_id": a.id, "albumartist": d["albumartist"], "album": d["album"], "path": d["dir"]}],
            "images": [{"path": i["path"], "size": i["size"], "mtime": i["mtime"]} for i in by],
            "checks": [says, f"plays from: {plays}",
                       "the image goes into the library first, and is checked there; only then the tracks go",
                       "the cover, scans and rip logs go over to it"]}  # fmt: skip


def release_of(album) -> dict:
    """What beets says of an album, in MusicBrainz' shape."""
    discs = defaultdict(list)
    for t in album.items():
        discs[t.disc or 1].append(t)
    date = "-".join(f"{v:0{w}d}" for v, w in ((album.year, 4), (album.month, 2), (album.day, 2)) if v)
    discogs = album.get("discogs_release")
    media = [{"position": n, "format": ts[0].media or "", "title": ts[0].disctitle or "", "tracks": [
                 {"id": t.mb_releasetrackid or "", "title": t.title, "length": round((t.length or 0) * 1000),
                  "artist-credit": [{"name": t.artist}], "recording": {"id": t.mb_trackid or ""}}
                 for t in sorted(ts, key=lambda t: t.track)]} for n, ts in sorted(discs.items())]  # fmt: skip
    return {"id": f"discogs:{discogs}" if discogs else album.mb_albumid or "", "title": album.album,
            "artist-credit": [{"name": album.albumartist}], "date": date, "country": album.country or "",
            "barcode": album.barcode or "",
            "release-group": {"id": album.mb_releasegroupid or "",
                              "first-release-date": f"{album.original_year or album.year or 0:04d}"},
            "label-info": [{"catalog-number": album.catalognum or "", "label": {"name": album.label or ""}}],
            "media": media}  # fmt: skip


def _papers(image: dict) -> list[str]:
    """The cue sheets and logs beside an image that are its own."""
    d, name = os.path.split(image["path"])
    stem, out = os.path.splitext(name)[0], []
    both = [n for n in sorted(os.listdir(d)) if ext_of(n) in ("cue", "log") and not n.startswith(".")]
    alone = len(parts.audio_names(os.listdir(d))) == 1
    for n in both:
        path = os.path.join(d, n)
        if not alone and os.path.splitext(n)[0] != stem:
            with open(path, "rb") as fh:
                if name not in decode_cue(fh.read(1 << 20))[0]:
                    continue
        out.append(path)
    return out


def _stage(unit: str, by: list[dict]) -> parts.Release:
    """The images and their papers as links in a folder of their own."""
    _unstage(unit)  # of a run cut short
    out = []
    for n, i in enumerate(by, 1):
        folder = os.path.join(unit, f"CD{n}") if len(by) > 1 else unit
        picks.makedirs_as(folder)
        for p in [i["path"], *_papers(i)]:
            os.link(p, os.path.join(folder, os.path.basename(p)))
        out.append(parts.Part(folder, [os.path.basename(i["path"])], True, i["seconds"], i["starts"], i["titles"],
                              i["performers"], rate=i["rate"], duration=i["duration"]))  # fmt: skip
    return parts.Release(unit, out)


def _unstage(unit: str) -> None:
    """The links that were not filed; a file with no other name stays."""
    for dp, _, fns in os.walk(unit):
        for n in fns:
            if os.lstat(os.path.join(dp, n)).st_nlink < 2:
                raise tasks.Stopped(f"not a link, so it is left: {os.path.join(dp, n)}")
    if os.path.isdir(unit):
        shutil.rmtree(unit)
        filing._rmdirs(os.path.dirname(unit))


def _hand_over(old: str, new: str) -> int:
    """The old album's cover, scans and logs as links in the new one's folder."""
    rest = [os.path.relpath(f["path"], old) for f in doubles._files(old)]
    rest = [r for r in rest if not _is_audio(r)]
    if any(_is_cover(r) for r in rest):  # the one the album had, not what the rip came with
        for n in filter(_is_cover, os.listdir(new)):
            os.remove(os.path.join(new, n))
    n = 0
    for r in rest:
        to = r
        if os.sep not in r and not _is_cover(r):
            to = os.path.join("rip" if r.lower().endswith(lf.RIP) else "artwork", r)
        dst = os.path.join(new, to)
        if not os.path.lexists(dst):
            picks.makedirs_as(os.path.dirname(dst))
            os.link(os.path.join(old, r), dst)
            n += 1
    return n


def _is_audio(name: str) -> bool:
    return bool(parts.audio_names([os.path.basename(name)]))


def _is_cover(rel: str) -> bool:
    return os.sep not in rel and os.path.splitext(rel)[0].lower() == "cover" and not _is_audio(rel)


def run(conn, settings, row, plan_: dict) -> dict:
    lib, r = doubles.open_library(settings), plan_["rows"][0]
    a = lib.get_album(r["album_id"])
    listed = {f["path"]: f["size"] for f in plan_["files"]}
    if a is None or os.path.normpath(doubles.describe(a)["dir"]) != os.path.normpath(r["path"]):
        raise tasks.Stopped(f"album {r['album_id']} moved or gone, nothing deleted")
    if {f["path"]: f["size"] for f in doubles._files(r["path"])} != listed:
        raise tasks.Stopped(f"changed since the plan, nothing deleted: {r['path']}")
    if lost := [i["path"] for i in plan_["images"] if not _unchanged(i)]:
        raise tasks.Stopped(f"the disc image is not as it was, nothing deleted: {lost[0]}")
    unit, release = plan_["unit"], release_of(a)
    artist = os.path.relpath(unit, _waiting(settings)).split(os.sep)[0]
    pl = picks.Place(artist, os.path.join(work_dir(settings), artist))
    filing.finish(conn, settings, pl)
    new = _in_already(conn, unit)
    if new is None:
        paths = [os.path.relpath(i["path"], bring.downloads(settings)) for i in plan_["images"]]
        rel = _stage(unit, _images_of(conn, settings, {"images": paths}))
        places = [(m["position"], 0) for m in release["media"]]
        os.makedirs(pl.bdir, exist_ok=True)
        try:
            new = store.get(conn, filing.put(conn, settings, pl, rel, places, release, row["ran_by"] or ""))
        except filing.Refused as e:
            _unstage(unit)
            raise tasks.Stopped(f"the disc image cannot be filed, nothing deleted: {e}") from None
        _unstage(unit)
    if wrong := filing.verify(new):
        raise tasks.Stopped(f"the disc image is in the library, but: {'; '.join(wrong)[:600]}; nothing deleted")
    _hand_over(r["path"], new["folder"])
    done = deletes.remove_listed(plan_)
    with lib.transaction():
        for i in a.items():
            i.remove(delete=False, with_album=False)
        a.remove(delete=False, with_items=False)
    conn.execute("DELETE FROM swaps WHERE album = ?", (r["album_id"],))
    return done | {"rows": 1, "album": store.public(new["id"]), "folder": _home(conn, settings, new, release)}


def _home(conn, settings, new: dict, release: dict) -> str:
    """The folder's own name is free now that the tracks are gone."""
    if filing.album_folder(settings, new, new["folder"]) == new["folder"]:
        return new["folder"]
    try:
        return filing.rematch(conn, settings, store.public(new["id"]), release, KIND)["folder"]
    except (filing.Refused, OSError) as e:
        tasks.event(conn, "disc image: kept its other folder name", KIND, None, album=new["folder"], why=str(e))
        return new["folder"]


def after(conn, settings, row, plan_: dict, result: dict) -> None:
    navidrome.request_scan(conn, settings, who=f"delete:{row['id']}")


deletes.kind(KIND, plan, run=run, after=after)


# --- for the page -----------------------------------------------------------------------------------------


def listing(conn) -> list[dict]:
    """What the last look found, each with its open plan (`delete`) or the
    task that makes one (`planning`)."""
    planned = {r["target"]: r["id"] for r in conn.execute(
        "SELECT id, target FROM deletes WHERE kind = ? AND state IN ('planned', 'running')", (KIND,))}  # fmt: skip
    planning = {json.loads(r["args"])["target"] for r in conn.execute(
        "SELECT args FROM tasks WHERE kind = 'delete-plan' AND state IN ('queued', 'running')"
        " AND json_extract(args, '$.kind') = ?", (KIND,))}  # fmt: skip
    rows = [{"id": r["album"], **json.loads(r["data"]), "delete": planned.get(str(r["album"])),
             "planning": str(r["album"]) in planning, "looked": r["updated"]}
            for r in conn.execute("SELECT * FROM swaps")]  # fmt: skip
    return sorted(rows, key=lambda r: (r["artist"].casefold(), r["year"] or 0, r["album"].casefold(), r["id"]))


def queue_plans(conn, albums: list[int], who: str) -> list[int]:
    """A plan for each of these; those that have one, or wait for it, are left."""
    todo = {r["id"] for r in listing(conn) if not r["delete"] and not r["planning"]}
    if lost := [a for a in albums if not conn.execute("SELECT 1 FROM swaps WHERE album = ?", (a,)).fetchone()]:
        raise ValueError(f"not in the list: album {lost[0]}; look again")
    return [tasks.enqueue(conn, "delete-plan", {"kind": KIND, "target": str(a)}, who=who)
            for a in dict.fromkeys(albums) if a in todo]  # fmt: skip
