"""A whole-disc release into the library, out of it, or onto another release.

Into the library (`put`): the discs' files move from the release's folder to
<library>/<album artist>/<first year> - <album>/, by a rename: a hard link
stays the link it was, and no byte of a disc is written. Beside each goes one
cue of yamlo's own, in UTF-8, with the release's titles. Loose tracks of the
same release get bytes of their own (a seeded file is never written), its
tags, and go into the same folder. The scans, logs and the rip's own cues
follow as with any import (artwork/, rip/), and a cover.jpg is made. Every
move is a row of the artist's move log, as beets' moves are, so the check,
the extras and the audit read whole discs as they read tracks.

What is to be done (`put`, `take_out`, `rematch`) is written down first
(<work dir>/<artist>/wholes/). What a killed task had begun is finished from
there by the next one of that artist (`finish`), never begun again. A `put`
that fails, instead of being killed, takes back what it moved.

`verify` looks at the result. `take_out` puts an album back into the inbox as
it came, `rematch` gives it another release in place, and the delete kind
`whole-remove` takes it out of the library for good, when every audio file
has another name left (the download it came from).
"""

import hashlib
import json
import logging
import os
import re

from .. import covers, db, deletes, links, tasks
from .. import library_files as lf
from ..audio import audio_hash
from ..media import track_length
from ..net import COVERARTARCHIVE
from ..normalise.cue import parse_cue_text
from ..text import safe_name
from . import loud, store
from .parts import FRAMES, Part, Release, lay, media_of

log = logging.getLogger("yamlo.wholes")

REMOVE = "whole-remove"
GOOD_FRONT = 500  # px a side: a rip's own front smaller than this is taken only when the archive has none


class Refused(Exception):  # noqa: N818 -- an answer, not an error
    """Nothing was changed; the message says why."""


# --- the release's details ----------------------------------------------------------------------


def credit(ac) -> str:
    return "".join(a.get("name", "") + a.get("joinphrase", "") for a in ac or [])


def _year(date) -> int | None:
    m = re.match(r"\d{4}", str(date or ""))
    return int(m.group(0)) if m and int(m.group(0)) else None


def album_of(rel: dict) -> dict:
    """What the album is called, from a release in MusicBrainz' shape."""
    li, rg = (rel.get("label-info") or [{}])[0], rel.get("release-group") or {}
    more = rel.get("info") or {}  # a Discogs release, or a person's details
    first = _year(rg.get("first-release-date")) or _year(more.get("original_date")) or _year(rel.get("date"))
    return {"albumartist": credit(rel.get("artist-credit")) or "Unknown Artist", "album": rel.get("title") or "",
            "year": first, "release_id": rel.get("id") or "",
            "info": {"date": rel.get("date") or "", "country": rel.get("country") or "",
                     "label": (li.get("label") or {}).get("name") or more.get("label") or "",
                     "catno": li.get("catalog-number") or more.get("catno") or "",
                     "barcode": rel.get("barcode") or "", "releasegroup": rg.get("id") or "",
                     "media": [m.get("format") or "" for m in media_of(rel)]}}  # fmt: skip


def discs_of(parts: list[Part], places: list[tuple[int, int]], rel: dict) -> list[dict]:
    """The `discs` of the album's row (store.py), without what filing adds.
    A disc has its medium's number; where a medium is several files (the
    sides of a record), each file is a disc of its own, in order, since the
    tracks of a cue sheet count from 1."""
    media = {m["position"]: m for m in media_of(rel)}
    images = [pos for p, (pos, _) in zip(parts, places, strict=True) if p.image]
    sides = len(set(images)) < len(images) or any(p.image and at for p, (_, at) in zip(parts, places, strict=True))
    out = []
    for i, (p, (pos, at)) in enumerate(sorted(zip(parts, places, strict=True), key=lambda x: x[1]), 1):
        tracks = []
        for n, t in enumerate(media[pos]["tracks"][at : at + len(p.seconds)]):
            rec = t.get("recording") or {}
            who = credit(t.get("artist-credit") or rec.get("artist-credit")) or credit(rel.get("artist-credit"))
            tracks.append({"n": n + 1 if sides else at + n + 1, "at": at + n + 1,
                           "title": t.get("title") or rec.get("title") or f"Track {at + n + 1:02d}", "artist": who,
                           "start": p.starts[n] if p.image else 0, "seconds": round(p.seconds[n], 2),
                           "listed": round(track_length(t), 1) or None, "recording": rec.get("id") or "",
                           "track": t.get("id") or "", "file": ""})  # fmt: skip
        out.append({"disc": i if sides else pos, "medium": pos, "format": media[pos].get("format") or "",
                    "subtitle": media[pos].get("title") or "", "image": p.image, "rate": p.rate,
                    "duration": p.duration, "tracks": tracks, "from": p.paths})  # fmt: skip
    return out


# --- names -----------------------------------------------------------------------------------------


def segment(name: str) -> str:
    """One folder of the path, as beets writes it."""
    s = re.sub(r"[\\/]", "_", name)
    s = re.sub(r'^\.|[\x00-\x1f]|[<>:"?*|]|\.$', "_", s).strip()
    return s.encode("utf-8")[:200].decode("utf-8", "ignore").strip() or "_"


def folder_name(a: dict, edition: bool = False) -> str:
    name = (f"{a['year']} - " if a["year"] else "") + a["album"]
    if edition:
        i = a["info"]
        said = i["catno"] or " ".join(x for x in (i["date"][:4], i["country"]) if x) or a["release_id"][:8]
        name += f" [{said}]"
    return segment(name)


def album_folder(settings, a: dict, mine: str = "") -> str:
    """Where the album goes: a folder that is free (or its own); a pressing
    of an album that is there has its number in the name."""
    top = os.path.join(str(settings.library_dir), segment(a["albumartist"]))
    names = [folder_name(a), folder_name(a, edition=True)]
    names += [f"{names[1]} ({n})" for n in range(2, 20)]
    for n in names:
        path = os.path.join(top, n)
        if path == mine or not os.path.exists(path) or not os.listdir(path):
            return path
    raise Refused(f"no free folder name for {names[0]}")


def name_files(discs: list[dict], album: str) -> None:
    """The names in the album's folder: "CD1.flac" and "CD1.cue" of a set, the
    album's own for a single disc, and "2-05 Title.flac" for a loose track."""
    many = len({d["disc"] for d in discs}) > 1
    for d in discs:
        if d["image"]:
            word = "CD" if "CD" in d["format"] or not d["format"] else "Disc "
            stem = f"{word}{d['disc']}" if many else safe_name(album)
            d["file"], d["cue"] = stem + os.path.splitext(d["from"][0])[1].lower(), f"{stem}.cue"
            continue
        d["file"] = d["cue"] = ""
        for t, src in zip(d["tracks"], d["from"], strict=True):
            t["file"] = safe_name(f"{d['disc']}-" * many + f"{t['n']:02d} {t['title']}") + os.path.splitext(src)[1]


def _line(v) -> str:
    return " ".join(str(v or "").replace('"', "'").split())


def edition_of(a: dict) -> str:
    """The number an album's folder has in brackets beside a namesake's:
    "ABC-1" of "1975 - Title [ABC-1]"; "" for a folder without one."""
    m = re.fullmatch(r" \[(.+)\]( \(\d+\))?", os.path.basename(a["folder"]).removeprefix(folder_name(a)))
    return m[1] + (m[2] or "") if m else ""


def release_uuid(a: dict) -> str:
    """The MusicBrainz release; "" for one of Discogs or by hand."""
    return a["release_id"] if re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", a["release_id"] or "") else ""


def ids_text(a: dict) -> str:
    """What tells the album from another edition with the same title. A music
    server that does not know these lines passes over them."""
    said = (("MUSICBRAINZ_ALBUMID", release_uuid(a)), ("ALBUMVERSION", _line(edition_of(a))))
    return "".join(f'REM {k} "{v}"\n' for k, v in said if v)


def cue_text(a: dict, d: dict, discs: int, ids: bool = True, levels: bool = True) -> str:
    """The disc's cue: the release's names over the starts the rip has.
    ids=False, levels=False: as yamlo wrote it before the cues said their
    release, and their levelling."""
    out = [f'REM DATE "{a["year"]}"'] if a["year"] else []
    if discs > 1:
        out += [f"REM DISCNUMBER {d['disc']}", f"REM TOTALDISCS {discs}"]
    out += loud.rem(a["info"], "album") * levels
    out += [f'PERFORMER "{_line(a["albumartist"])}"', f'TITLE "{_line(a["album"])}"', f'FILE "{d["file"]}" WAVE']
    for n, t in enumerate(d["tracks"], 1):
        s = t["start"]
        out += [f"  TRACK {n:02d} AUDIO", f'    TITLE "{_line(t["title"])}"', f'    PERFORMER "{_line(t["artist"])}"',
                *["    " + x for x in loud.rem(t, "track") * levels],
                f"    INDEX 01 {s // (60 * FRAMES):02d}:{s // FRAMES % 60:02d}:{s % FRAMES:02d}"]  # fmt: skip
    return ids_text(a) * ids + "\n".join(out) + "\n"


def old_cues(a: dict) -> dict[str, bytes]:
    """{cue: what it is to be}: the album's cues that are yamlo's own of
    before `ids_text`, or of before the levelling was known. One that anything else changed is not among them."""
    out, count = {}, len({d["disc"] for d in a["discs"]})
    for d in a["discs"]:
        path = os.path.join(a["folder"], d["cue"])
        if not d["image"] or not os.path.isfile(path):
            continue
        with open(path, "rb") as fh:
            have = fh.read()
        new = cue_text(a, d, count).encode()
        before = [cue_text(a, d, count, ids=i, levels=v).encode() for i in (True, False) for v in (True, False)]
        if have != new and have in before:
            out[path] = new
    return out


def renew_cues(a: dict) -> int:
    """Those written again, with the release and the levelling in them; how many."""
    old = old_cues(a)
    for path, text in old.items():
        _write(path, text)
    return len(old)


def loose_tags(a: dict, d: dict, t: dict, discs: int) -> dict:
    """A loose track's tags: what makes it one album with the discs beside
    it, so the same ids as its cues and no others: a music server would take
    the track for an album of its own."""
    return {"title": t["title"], "artist": t["artist"], "albumartist": a["albumartist"], "album": a["album"],
            "track": t["n"], "tracktotal": None, "disc": d["disc"] if discs > 1 else None,
            "disctotal": discs if discs > 1 else None, "year": a["year"], "month": None, "day": None,
            "original_year": None, "original_month": None, "original_day": None,
            "mb_albumid": release_uuid(a) or None, "albumdisambig": edition_of(a) or None,
            "mb_releasetrackid": None, "mb_trackid": None, "mb_releasegroupid": None, "mb_albumartistid": None,
            "albumtype": None, "albumtypes": None, "comp": None, "catalognum": None, "barcode": None,
            "label": None, "country": None, "media": None, "albumstatus": None, **loud.tags(a, t)}  # fmt: skip


# --- into the library --------------------------------------------------------------------------------


def _write(path: str, data: bytes) -> None:
    tmp = f"{path}.yamlo-tmp"
    with open(tmp, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)


def _notes(pl) -> str:
    return os.path.join(pl.out, "wholes")


def _move(pl, src: str, dst: str, release: str) -> None:
    """One file, and its row in the move log; what is done already is left."""
    from ..picks import append_tsv, read_tsv

    if os.path.exists(src):
        if os.path.exists(dst):
            raise Refused(f"another file is there already: {dst}")
        os.rename(src, dst)
    elif not os.path.exists(dst):
        raise Refused(f"not there any more: {src}")
    last = next((r for r in reversed(read_tsv(pl.moves)) if len(r) > 3 and src in (r[2], r[3])), None)
    if last is None or last[2:4] != [src, dst]:  # one that came back has a row in between
        append_tsv(pl.moves, [[db.now(), "item_moved", src, dst, "", release]])


def put(conn, settings, pl, rel: Release, places: list[tuple[int, int]], release: dict, who: str = "",
        client=None) -> int:  # fmt: skip
    """The release into the library; the album's (negative) id. `pl`: the
    artist's place (picks.Place), whose logs the moves go into."""
    from ..picks import read_tsv

    if rel.why:
        raise Refused(rel.why[0])
    a = album_of(release)
    a["discs"] = discs_of(rel.parts, places, release)
    name_files(a["discs"], a["album"])
    a.update(folder=album_folder(settings, a), source=rel.unit, artist_folder=pl.artist)
    known = {}
    if os.path.exists(pl.manifest):
        man = lf.read_manifest(pl.manifest)
        from ..picks import gathers, original, ungather

        chain, parked = gathers(pl), read_tsv(pl.parked)
        for d in a["discs"]:
            for p in d["from"]:
                known[p] = man.get(original(ungather(p, chain), parked))
    for d in a["discs"]:
        d["hashes"] = [list(known.get(p) or audio_hash(p)) for p in d["from"]]
    try:
        loud.level(a, [d["from"] for d in a["discs"]], settings.workers)
    except (loud.Unread, OSError) as e:  # the album is no worse without
        log.warning("no levelling for a whole-disc album: %s", e)
        tasks.event(conn, "whole disc: not levelled", who, None, album=a["folder"], why=str(e))
    name = "put-" + hashlib.sha1(rel.unit.encode("utf-8", "surrogateescape")).hexdigest()[:16]
    return _begin(conn, settings, pl, name, {"op": "put", "album": a, "who": who}, client)["id"]


def _begin(conn, settings, pl, name: str, doc: dict, client=None) -> dict:
    os.makedirs(_notes(pl), exist_ok=True)
    note = os.path.join(_notes(pl), f"{name}.json")
    if os.path.exists(note):
        raise Refused("a task that was cut short is not finished yet for it: run it again")
    _write(note, json.dumps(doc, ensure_ascii=False).encode("utf-8", "surrogateescape"))
    return _carry(conn, settings, pl, note, client)


def _carry(conn, settings, pl, note: str, client=None) -> dict:
    """What a note says, done from wherever it was left; the note goes at the
    end. One that cannot be done is set aside (.stuck), so that nothing else
    of the artist waits for it."""
    with open(note, encoding="utf-8", errors="surrogateescape") as fh:
        doc = json.load(fh)
    try:
        out = CARRY[doc["op"]](conn, settings, pl, doc, client)
    except Refused as e:
        if getattr(e, "clean", False):
            os.remove(note)
        else:
            os.replace(note, note + ".stuck")
        raise
    os.remove(note)
    return out


def finish(conn, settings, pl, client=None) -> list[dict]:
    """What killed tasks of the artist had begun, finished: for each its
    `op`, the release's folder `source`, and its result, or `why` not."""
    d, out = _notes(pl), []
    for n in sorted(os.listdir(d)) if os.path.isdir(d) else ():
        if not n.endswith(".json"):
            continue
        path = os.path.join(d, n)
        with open(path, encoding="utf-8", errors="surrogateescape") as fh:
            doc = json.load(fh)
        said = {"op": doc["op"], "source": doc["album"]["source"], "id": doc.get("id")}
        try:
            said |= _carry(conn, settings, pl, path, client)
        except Refused as e:
            said["why"] = str(e)
        except OSError as e:  # the disk: the note stays, for the next time
            said["why"] = f"{type(e).__name__}: {e}"
        tasks.event(conn, "whole disc: a task cut short finished", "", None, **said)
        out.append(said)
    return out


def _pairs(a: dict) -> list[tuple[str, str]]:
    """(where it comes from, its name in the album's folder) of each file."""
    return [(src, os.path.join(a["folder"], n)) for d in a["discs"]
            for src, n in zip(d["from"], [d["file"]] if d["image"] else [t["file"] for t in d["tracks"]],
                              strict=True)]  # fmt: skip


def _carry_put(conn, settings, pl, doc: dict, client) -> dict:
    a = doc["album"]
    folder, unit = a["folder"], a["source"]
    count = len({d["disc"] for d in a["discs"]})
    try:
        _audio_in(pl, a, count)
    except Exception as e:
        why = str(e) if isinstance(e, Refused) else f"{type(e).__name__}: {e}"
        no = Refused(why)
        no.clean = _take_back(pl, a, count)
        if not no.clean:
            no = Refused(f"{why}; and not every file could be put back, see {folder}")
        raise no from e
    # the music is in; what else there is to it never takes it back
    try:
        if not os.path.exists(os.path.join(folder, "cover.jpg")):
            data = cover(settings, unit, a, client)
            if data:
                _write(os.path.join(folder, "cover.jpg"), data)
        lf.extras(pl.moves, [unit], os.path.join(pl.bdir, "extras.tsv"))
    except OSError as e:
        log.warning("the cover or the extras of a whole-disc album: %s", type(e).__name__)
        tasks.event(conn, "whole disc: extras left behind", "", None, album=folder, why=type(e).__name__)
    return {"id": store.save(conn, a, doc["who"])}


def _audio_in(pl, a: dict, count: int) -> None:
    from ..picks import makedirs_as, write_all

    makedirs_as(a["folder"])
    tags = []
    for d in a["discs"]:
        for t, src in zip(d["tracks"], d["from"], strict=True) if not d["image"] else ():
            if os.path.exists(src):
                links.own_copy(src)
                tags.append((src, loose_tags(a, d, t, count)))
    refused = write_all(pl, None, tags) if tags else None
    if refused:
        raise Refused(refused[1])
    for src, dst in _pairs(a):
        _move(pl, src, dst, a["release_id"])
    for d in a["discs"]:
        if d["image"]:
            _write(os.path.join(a["folder"], d["cue"]), cue_text(a, d, count).encode())


def _take_back(pl, a: dict, count: int) -> bool:
    """Every file where it came from again; False when one is not."""
    from ..picks import append_tsv

    whole = True
    for src, dst in _pairs(a):
        if os.path.exists(src):
            continue
        try:
            os.rename(dst, src)
            append_tsv(pl.moves, [[db.now(), "item_moved", dst, src, "", a["release_id"]]])
        except OSError:
            whole = False
    if not whole:
        return False
    for d in a["discs"]:
        path = os.path.join(a["folder"], d["cue"])
        if d["image"] and os.path.isfile(path):
            with open(path, "rb") as fh:
                mine = fh.read() == cue_text(a, d, count).encode()
            if mine:
                os.remove(path)
    _rmdirs(a["folder"], os.path.dirname(a["folder"]))
    return True


def _rmdirs(*dirs: str) -> None:
    for d in dirs:
        if os.path.isdir(d) and not os.listdir(d):
            os.rmdir(d)


def cover(settings, unit: str, a: dict, client=None) -> bytes | None:
    """The rip's own front when it is square and large enough, else the Cover
    Art Archive's (by the release, then its group), else the rip's own as it
    is. Never a reason to fail."""
    from .. import play

    stems = tuple(os.path.splitext(os.path.basename(p))[0] for d in a["discs"] for p in d["from"])
    mine, good = None, False
    dirs = [unit] + sorted({os.path.dirname(p) for d in a["discs"] for p in d["from"]} - {unit})
    for d in dirs:
        pick = play.front(d, "", stems) if os.path.isdir(d) else ""
        if not pick:
            continue
        path = os.path.join(d, pick)
        info = covers.image_info(path)
        shape = covers.ratio(info)
        try:
            with open(path, "rb") as fh:
                data = covers.prepare(fh.read())
        except tasks.Stopped:
            continue
        mine = mine or data
        if shape and covers.SQUARE[0] <= shape <= covers.SQUARE[1] and min(info["width"], info["height"]) >= GOOD_FRONT:
            mine, good = data, True
            break
    if good or client is None:
        return mine
    for kind, mbid in (("release", a["release_id"]), ("release-group", a["info"]["releasegroup"])):
        if not covers.UUID.fullmatch(mbid or ""):
            continue
        try:
            data = client.get_bytes(f"{COVERARTARCHIVE}/{kind}/{mbid}/front", covers.FETCH_LIMIT)
            if data:
                return covers.prepare(data)
        except Exception:  # noqa: BLE001, S112 -- the archive is a help, not a need
            continue
    return mine


# --- the check after it -------------------------------------------------------------------------------


def verify(a: dict, audio: bool = True) -> list[str]:
    """What is wrong with an album as it lies there; [] when nothing: each
    disc's audio is the one that was imported, and its cue gives every track
    of the release at the place the rip has it. audio=False: the cues only."""
    out = []
    count = len({d["disc"] for d in a["discs"]})
    for d in a["discs"]:
        names = [d["file"]] if d["image"] else [t["file"] for t in d["tracks"]]
        for n, want in zip(names, d.get("hashes") or [None] * len(names), strict=True):
            path = os.path.join(a["folder"], n)
            if not os.path.isfile(path):
                out.append(f"{n}: not there")
            elif audio and want and list(audio_hash(path)) != want:
                out.append(f"{n}: other audio than was imported")
        if not d["image"]:
            continue
        try:
            with open(os.path.join(a["folder"], d["cue"]), encoding="utf-8") as fh:
                text = fh.read()
        except OSError:
            out.append(f"{d['cue']}: not there")
            continue
        got = parse_cue_text(text)["files"]
        starts = [t["idx"].get(1) for t in got[0]["tracks"]] if len(got) == 1 else []
        if len(got) != 1 or got[0]["file"] != d["file"] or starts != [t["start"] for t in d["tracks"]]:
            out.append(f"{d['cue']}: not the tracks the disc has")
        elif d["duration"] and starts[-1] >= d["duration"] * FRAMES:
            out.append(f"{d['cue']}: its last track starts after the disc ends")
        elif text != cue_text(a, d, count):
            out.append(f"{d['cue']}: changed by something else")
    return out


# --- out of it again ------------------------------------------------------------------------------------


def _log_of(settings, a: dict):
    from ..picks import Place
    from ..pipeline import work_dir

    return Place(a["artist_folder"], os.path.join(work_dir(settings), a["artist_folder"]))


def _came_from(settings, pl, a: dict) -> tuple[dict[str, str], str]:
    """({file in the album: the path it goes back to}, the release's folder
    there): where it was imported from when that is in the inbox, else the
    same path under the inbox."""
    from ..picks import read_tsv, under

    inbox, share = str(settings.inbox_dir), str(settings.music_root)
    unit = a["source"]

    def back(p: str) -> str:
        return p if under(p, inbox) else os.path.join(inbox, os.path.relpath(p, share))

    first: dict[str, str] = {}
    for r in read_tsv(pl.moves):
        if len(r) >= 4 and r[1] == "item_moved":
            first[r[3]] = first.pop(r[2], r[2])  # moved on inside the library: still where it came from
    return {p: back(first[p]) for p in store.files(a) if p in first}, back(unit)


def take_out(conn, settings, album_id: int, who: str = "", task_id: int | None = None) -> dict:
    """The album's files back in the inbox as they came, for a person to pick
    again; yamlo's own cues go. Refused, with nothing moved, when it cannot."""
    from ..picks import COVER_WORDS, _names_at

    a, before = _ready(conn, settings, album_id)
    if before.get("op") == "undo":
        return before
    if not settings.inbox_dir:
        raise Refused("no inbox set")
    pl = _log_of(settings, a)
    plan, root = _came_from(settings, pl, a)
    lost = [p for p in store.files(a) if p not in plan]
    if lost:
        raise Refused(f"not in the move log: {lost[0]}")
    cues = {os.path.join(a["folder"], d["cue"]) for d in a["discs"] if d.get("cue")}
    audio, unknown = len(plan), []
    for dp, _, fns in os.walk(a["folder"]):
        for n in sorted(fns):
            p = os.path.join(dp, n)
            sub = os.path.relpath(p, a["folder"])
            head = sub.split(os.sep)[0]
            if p in plan or p in cues:
                continue
            if head in ("rip", "artwork") and sub != head:
                plan[p] = os.path.join(root, sub[len(head) + 1 :])
            elif os.sep not in sub and os.path.splitext(n)[0].lower() == "cover":
                plan[p] = ""  # below: where the next import finds it
            else:
                unknown.append(sub)
    if unknown:
        raise Refused(f"files in the album folder this does not know: {unknown[:10]}")
    names = _names_at(root) + [os.path.basename(d) for d in plan.values() if d and os.path.dirname(d) == root]
    taken = any(os.path.splitext(n)[1].lower() in (".jpg", ".jpeg", ".png") and any(w in n.lower() for w in COVER_WORDS)
                for n in names)  # fmt: skip
    for p, d in plan.items():
        if not d:
            name = os.path.basename(p)
            plan[p] = os.path.join(root, *(["Covers", f"cover (from the undone import){os.path.splitext(name)[1]}"]
                                           if taken else [name]))  # fmt: skip
    clash = next((d for p, d in plan.items() if os.path.exists(d)), "") or (
        "two files to one name" if len(set(plan.values())) < len(plan) else "")  # fmt: skip
    gone = next((p for p in plan if not os.path.exists(p)), "")
    if clash or gone:
        raise Refused(f"{clash} exists" if clash else f"not there any more: {gone}")
    doc = {"op": "undo", "id": int(album_id), "album": {"source": a["source"], "folder": a["folder"]}, "root": root,
           "plan": list(plan.items()), "cues": sorted(cues), "files": audio, "who": who, "task": task_id}  # fmt: skip
    return _begin(conn, settings, pl, f"album{album_id}", doc)


def _ready(conn, settings, album_id: int) -> tuple[dict, dict]:
    """The album's row, and what a killed task had begun with it, finished
    first ({} when nothing)."""
    a = store.any_state(conn, album_id)
    if a is None:
        raise Refused(f"no whole-disc album {album_id}")
    pl, before = _log_of(settings, a), {}
    note = os.path.join(_notes(pl), f"album{album_id}.json")
    if os.path.exists(note):
        with open(note, encoding="utf-8", errors="surrogateescape") as fh:
            op = json.load(fh)["op"]
        before = {"op": op, **_carry(conn, settings, pl, note)}
        a = store.any_state(conn, album_id)
    if a["state"] != store.THERE and before.get("op") != "undo":
        raise Refused(f"no whole-disc album {album_id}")
    return a, before


def _carry_undo(conn, settings, pl, doc: dict, client=None) -> dict:
    from ..picks import append_tsv, makedirs_as, read_tsv

    a, root, plan = doc["album"], doc["root"], doc["plan"]
    clash = next((d for p, d in plan if os.path.exists(p) == os.path.exists(d)), "")
    if clash:
        raise Refused(f"{clash}: there twice, or nowhere")
    for p, d in plan:
        if os.path.exists(p):
            makedirs_as(os.path.dirname(d))
            os.rename(p, d)
    for c in doc["cues"]:
        if os.path.exists(c):
            os.remove(c)
    log_path = os.path.join(pl.out, "undone.tsv")
    said = {tuple(r[1:4]) for r in read_tsv(log_path)} if os.path.exists(log_path) else set()
    rows = [(str(doc["id"]), p, d) for p, d in plan]
    append_tsv(log_path, [[db.now(), *r] for r in rows if r not in said])
    if root != a["source"]:
        append_tsv(pl.parked, [[db.now(), "album", a["source"], root]])
    for dp, _, _ in sorted(os.walk(a["folder"]), key=lambda w: -len(w[0])):
        _rmdirs(dp)
    store.set_state(conn, doc["id"], "undone")
    tasks.event(conn, "whole disc undone", doc["who"], doc["task"], album=a["folder"], folder=root, files=doc["files"])
    return {"album": a["folder"], "folder": root, "files": doc["files"], "extras": len(plan) - doc["files"]}


# --- onto another release ---------------------------------------------------------------------------------


def parts_of(a: dict) -> list[Part]:
    """The album's row as the parts it was made from."""
    return [Part(a["folder"], [d["file"]] if d["image"] else [t["file"] for t in d["tracks"]], d["image"],
                 [t["seconds"] for t in d["tracks"]], [t["start"] for t in d["tracks"]] if d["image"] else [],
                 rate=d["rate"], duration=d["duration"]) for d in a["discs"]]  # fmt: skip


def places_for(a: dict, release: dict) -> list[tuple[int, int]] | str:
    """How the album lies on a release a person picked: by the lengths, else
    by the track counts; a disc the release has more is no reason against it."""
    parts = parts_of(a)
    got = lay(parts, release, whole=False)
    return lay(parts, release, lengths=False, whole=False) if isinstance(got, str) else got


def rematch(conn, settings, album_id: int, release: dict, who: str = "", task_id: int | None = None) -> dict:
    """The album on another release: new cues, the tags of loose tracks, and
    the folder's name. The discs' files are not written."""
    from ..picks import write_all

    a, before = _ready(conn, settings, album_id)
    if before.get("op") == "undo":
        raise Refused("the album was just taken back to the inbox")
    lost = [p for p in store.files(a) if not os.path.isfile(p)]
    if lost:
        raise Refused(f"not there any more: {lost[0]}")
    places = places_for(a, release)
    if isinstance(places, str):
        raise Refused(places)
    other = [x for x in store.by_release(conn, release.get("id") or "") if x["id"] != a["id"]]
    if other:
        raise Refused(f"the library has that release already: album {store.public(other[0]['id'])}")
    pl, parts = _log_of(settings, a), parts_of(a)
    new = album_of(release)
    new["discs"] = discs_of(parts, places, release)
    old_hash = {p: h for d in a["discs"]
                for p, h in zip([d["file"]] if d["image"] else [t["file"] for t in d["tracks"]], d["hashes"],
                                strict=True)}  # fmt: skip
    for d in new["discs"]:
        d["hashes"] = [old_hash[os.path.basename(p)] for p in d["from"]]
    loud.carry(a, new, os.path.basename)
    name_files(new["discs"], new["album"])
    folder = album_folder(settings, new, a["folder"])
    count = len({d["disc"] for d in new["discs"]})
    tags = [(src, loose_tags({**new, "folder": folder}, d, t, count)) for d in new["discs"] if not d["image"]
            for t, src in zip(d["tracks"], d["from"], strict=True)]  # fmt: skip
    refused = write_all(pl, task_id, tags) if tags else None
    if refused:
        raise Refused(refused[1])
    names = [n for d in new["discs"] for n in ([d["file"]] if d["image"] else [t["file"] for t in d["tracks"]])]
    old = [p for d in new["discs"] for p in d["from"]]
    others = set(os.listdir(a["folder"])) - {os.path.basename(p) for p in old} - {d["cue"] for d in a["discs"]}
    taken = others & {*names, *(d["cue"] for d in new["discs"] if d["cue"])}
    if taken:
        raise Refused(f"another file has the name {sorted(taken)[0]}")
    # by inode: whatever a file is called when a killed run is taken up again
    doc = {"op": "rematch", "id": int(album_id), "album": {"source": a["source"], "folder": a["folder"]},
           "new": {**new, "folder": folder}, "cues": [d["cue"] for d in a["discs"] if d.get("cue")],
           "files": [[os.stat(p).st_ino, p, n] for p, n in zip(old, names, strict=True)], "who": who,
           "task": task_id, "at": db.now()}  # fmt: skip
    return _begin(conn, settings, pl, f"album{album_id}", doc)


def _carry_rematch(conn, settings, pl, doc: dict, client=None) -> dict:
    from ..picks import append_tsv, makedirs_as, read_tsv

    new, was = doc["new"], doc["album"]["folder"]
    folder, at = new["folder"], was if os.path.isdir(was) else new["folder"]
    now = {e.inode(): e.name for e in os.scandir(at) if e.is_file(follow_symlinks=False)} if os.path.isdir(at) else {}
    lost = next((p for ino, p, _ in doc["files"] if ino not in now), "")
    if lost:
        raise Refused(f"not there any more: {lost}")
    # the names change among themselves (a disc order corrected): through names of their own
    changed = [(now[ino], n) for ino, _, n in doc["files"] if now[ino] != n]
    for have, n in changed:
        if have != n + ".yamlo-tmp":
            os.rename(os.path.join(at, have), os.path.join(at, n + ".yamlo-tmp"))
    for _, n in changed:
        os.rename(os.path.join(at, n + ".yamlo-tmp"), os.path.join(at, n))
    count = len({d["disc"] for d in new["discs"]})
    cues = {d["cue"]: cue_text(new, d, count).encode() for d in new["discs"] if d["image"]}
    for c in doc["cues"]:
        if c not in cues and os.path.exists(os.path.join(at, c)):
            os.remove(os.path.join(at, c))
    for c, text in cues.items():
        _write(os.path.join(at, c), text)
    if at != folder:
        makedirs_as(os.path.dirname(folder))
        _rmdirs(folder)  # an empty one
        os.rename(at, folder)
        _rmdirs(os.path.dirname(at))
    # one row each, after all of them moved: a name taken over by another disc
    # goes through a name of its own, so the log can be followed
    tmp = [(p, os.path.join(folder, n)) for _, p, n in doc["files"] if p != os.path.join(folder, n)]
    key = f"#{doc['task'] or 0}-{doc['at']}"
    rows = [(s, d + key) for s, d in tmp] + [(d + key, d) for _, d in tmp]
    said = {tuple(r[2:4]) for r in read_tsv(pl.moves)}
    append_tsv(pl.moves, [[db.now(), "item_moved", s, d, "", new["release_id"]] for s, d in rows if (s, d) not in said])
    conn.execute(
        "UPDATE wholes SET folder = ?, albumartist = ?, album = ?, year = ?, release_id = ?, info = ?, discs = ?,"
        " who = ?, updated = ? WHERE id = ?",
        (folder, new["albumartist"], new["album"], new["year"], new["release_id"],
         json.dumps(new["info"], ensure_ascii=False), json.dumps(new["discs"], ensure_ascii=False), doc["who"],
         db.now(), -doc["id"]),
    )  # fmt: skip
    tasks.event(conn, "whole disc re-matched", doc["who"], doc["task"], album=folder, release=new["release_id"])
    return {"album_after": doc["id"], "folder": folder, "problems": verify(store.get(conn, doc["id"]))}


CARRY = {"put": _carry_put, "undo": _carry_undo, "rematch": _carry_rematch}


# --- for good ---------------------------------------------------------------------------------------------


def _last_copies(paths: list[str]) -> list[str]:
    return [p for p in paths if os.path.exists(p) and os.stat(p).st_nlink < 2]


def plan_remove(conn, settings, target: str) -> dict:
    a = store.get(conn, int(target)) if str(target).lstrip("-").isdigit() else store.by_folder(conn, target)
    if a is None:
        raise tasks.Stopped(f"no whole-disc album {target}")
    last = _last_copies(store.files(a))
    if last:
        raise tasks.Stopped(f"{len(last)} audio files have no other copy (the download is gone), so nothing is"
                            f" planned: {'; '.join(last[:5])}")  # fmt: skip
    files, dirs = [], []
    for dp, _, fns in os.walk(a["folder"]):
        dirs.append(dp)
        files += [{"path": os.path.join(dp, n), "size": os.lstat(os.path.join(dp, n)).st_size} for n in sorted(fns)]
    dirs.append(os.path.dirname(a["folder"]))  # the artist's, when that empties it
    return {"files": files, "dirs": dirs, "album": store.public(a["id"]),
            "summary": f"{a['albumartist']} – {a['album']}: out of the library; its {len(store.files(a))} audio files"
            " stay in the downloads", "checks": ["every audio file has another link: no music is deleted"]}  # fmt: skip


def run_remove(conn, settings, row, plan: dict) -> dict:
    a = store.get(conn, plan["album"])
    last = _last_copies(store.files(a)) if a else []
    if last:
        raise tasks.Stopped(f"{len(last)} audio files have no other copy any more, nothing deleted: {last[0]}")
    return deletes.remove_listed(plan)


def after_remove(conn, settings, row, plan: dict, result: dict) -> None:
    from .. import navidrome

    store.set_state(conn, plan["album"], "removed")
    navidrome.request_scan(conn, settings, who=REMOVE)


deletes.kind(REMOVE, plan_remove, run=run_remove, after=after_remove)
