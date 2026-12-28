"""Doubles: one MusicBrainz release on two or more albums of the library.

Rule 4: the same album title is never a double (pressings are their own
releases); the same `mb_albumid` on two albums is.

One row in `doubles` per release and source (documented choice: a person
decides per release, "keep this copy" or "keep all", so every copy of the
release sits in one row, side by side):

  source 'plan'     task kind `doubles-plan` over beets' library (every
                    release on 2+ albums, or those touching one artist
                    folder: an album with that `wave_folder`, or under
                    <library>/<artist>/)
  source 'refused'  review cards whose pick the doubles guard refused
                    (status `double`), and the rows of each artist's
                    `beets/doubles-refused.tsv`: the candidate copy (the
                    folder in the inbox) beside the library's album(s)
  source 'import'   an earlier tool's `resolve.tsv` rows with the verdict
                    `different` (`yamlo import-doubles`)
  source 'split'    two albums of two releases that are one album twice,
                    put here from Split albums (split_pair.py); keyed
                    "split:<id>+<id>", not by one release

`copies` is a list, one dict per copy: `id` ("album:<beets id>" for an album
of the library, "card:<card id>" or "folder:<md5>" for a refused candidate),
`source` (library, wave <n>, intake, refused pick), formats, bits/rate,
tracks, the audio hashes, `match` (how many of its tracks' audio is also in
the suggested copy), its own `verdict` and `note`. `keep` is the suggested
copy's id; `verdict` the row's verdicts, joined with "+" when the extra
copies differ.

Each copy also says where it came from (`origin`: the folders its files
were moved from, by the move logs; a refused candidate's, by parked.tsv).
The task kind `doubles-compare` adds `checks` to each copy of a row (its
rip log, decode, spectrum, dynamics, and its audio against the suggested
copy's) and `better` to the copy the checks prefer (compare.py); a plan run
keeps both while a copy's audio hashes stay the same.

The plan's rules are the earlier tool's, unchanged. The audio hash of each
album's files (`audio.audio_hash`: tags do not count). The copy that stays:
an intake copy, else the best quality (`pressings.quality`), else FLAC over
another lossless format, else a folder without a `%aunique` suffix, else
the oldest album. Each other copy:
  identical   the same audio (or two lossless formats with the same decoded
              audio: FLAC beside its ALAC conversion): it can go
  upgrade     the kept copy is clearly better (`pressings.better`) and has
              every track: the worse one can go too
  different   another rip or pressing of the same quality, a wrong match, or
              a copy with a disc the kept one lacks: a person decides
  hold        a file is missing; an intake copy (never moved); tracks with
              Navidrome annotations (stars, plays, ratings) still to carry
              over; both albums in one folder

Albums of one release with no disc in common are its parts (a disc that came
in later, on its own), not copies: they get no row.

A row's state: open (a person decides: a `different` copy, a refused pick),
ready (an `identical` or `upgrade` copy can go without a decision), hold,
decided (a person chose; some album of the library goes), kept (a person
kept every copy, or nothing in the library goes), quarantined, freed, gone
(no longer a double when the plan ran again). A plan run leaves decided and
kept rows as the person left them.

Moving into the quarantine is rule 5's (a person runs it): the delete kind
`doubles-quarantine` (this is the earlier tool's `apply`). Its plan lists
the album folders that would move and the beets rows that would go; the run
moves each folder to <music root>/_doubles/<path under the library>,
removes the album's rows from beets' database without deleting a file, and
appends to <work dir>/doubles/quarantined.tsv (the earlier tool's columns,
which `free-originals` follows). Then a `doubles-free` plan is queued for
each moved folder: the earlier tool's `free`, a delete a person runs once
every audio file there is in the kept copy (the same audio hash; for
`identical`, the same decoded audio; for `your pick`, the person's decision;
for `upgrade`, the kept copy has as many tracks).

A refused pick is never retried by itself. Keeping its candidate queues the
card's import with `keep_double` (picks.py: the doubles guard is off for
that import, `pressings.doubles: no`); keeping only the candidate also drops
the library's copy, and its quarantine is planned once the import is in.
"""

import contextlib
import csv
import hashlib
import json
import logging
import os
import re
from collections import Counter, defaultdict
from types import SimpleNamespace

from . import compare, db, deletes, picks, tasks
from .audio import audio_hash, pcm_md5
from .beetsplug.pressings import LOSSLESS as Q_LOSSLESS
from .beetsplug.pressings import better, quality
from .beetsplug.pressings import describe as quality_text
from .review import Refused
from .text import ext_of
from .wholes import store as wholes

log = logging.getLogger("yamlo.doubles")

# the earlier tool's list (no TTA): two of these with the same decoded audio are one copy
LOSSLESS = {"FLAC", "ALAC", "APE", "WAV", "WavPack", "AIFF"}
# %aunique{} adds " [disambiguator]" to the second album of a title
AUNIQUE = re.compile(r"\s\[[^\]]+\]$")
QUARANTINE = "_doubles"
OPEN = ("open", "ready", "hold")
STATES = ("open", "ready", "hold", "decided", "kept", "quarantined", "freed", "gone")
ORDER = ("different", "upgrade", "identical", "hold")
REFUSED_PICK = "refused pick"
LOG_HEADER = ["at", "event", "from", "to", "mbid", "removed_album", "kept_album", "kept_dir", "why"]


# --- beets' library, read in-process -------------------------------------------------


def library_db(settings) -> str:
    """beets' database, as make_beets names it."""
    if settings.beets_config_dir:
        return str(settings.beets_library or "")
    if settings.beets_dir:
        return os.path.join(str(settings.beets_dir), "library.db")
    return str(settings.beets_library or "")


def open_library(settings):
    from beets.library import Library

    path = library_db(settings)
    if not path or not os.path.exists(path):
        raise tasks.Stopped(f"no beets library at {path or '(not set)'}")
    return Library(path, str(settings.library_dir or "/"))


def _albums_of(lib, mbid: str) -> list:
    from beets.dbcore.query import MatchQuery

    return sorted(lib.albums(MatchQuery("mb_albumid", mbid)), key=lambda a: a.id)


def rate_of(items) -> str:
    if not items:
        return ""
    if all(i.format in Q_LOSSLESS for i in items):
        bits = min(i.bitdepth or 16 for i in items)
        rate = min(i.samplerate or 44100 for i in items)
        return f"{bits} bit / {rate / 1000:g} kHz"
    return f"{min(i.bitrate or 0 for i in items if i.format not in Q_LOSSLESS) // 1000} kbit/s"


def describe(a) -> dict:
    items = list(a.items())
    intake = any(i.get("intake") == "lidarr" for i in items)
    wave = str(a.get("wave", "") or "")
    q = quality(items)
    return {
        "id": f"album:{a.id}", "album_id": a.id, "mbid": a.mb_albumid, "albumartist": a.albumartist,
        "album": a.album, "dir": os.fsdecode(a.item_dir()) if items else "", "tracks": len(items),
        "discs": sorted({i.disc or 1 for i in items}),
        "formats": ",".join(sorted({i.format for i in items})), "wave": wave,
        "wave_folder": str(a.get("wave_folder", "") or ""), "intake": intake,
        "source": "intake" if intake else (f"wave {wave}" if wave else "library"),
        "paths": [os.fsdecode(i.path) for i in items], "q": list(q), "quality": quality_text(q),
        "rate": rate_of(items),
    }  # fmt: skip


EXT_FORMATS = {"flac": "FLAC", "wv": "WavPack", "ape": "APE", "wav": "WAV", "mp3": "MP3", "m4a": "AAC"}


def describe_whole(a: dict) -> dict:
    """An album kept as whole discs, as `describe` gives one of beets."""
    from mediafile import MediaFile

    paths, items = wholes.files(a), []
    for p in paths:
        with contextlib.suppress(Exception):  # one that does not read is missing in the hashes below
            m = MediaFile(p)
            items.append(SimpleNamespace(format=EXT_FORMATS.get(ext_of(p), m.format), bitdepth=m.bitdepth,
                                         samplerate=m.samplerate, bitrate=m.bitrate))  # fmt: skip
    aid, q = wholes.public(a["id"]), quality(items)
    return {
        "id": f"album:{aid}", "album_id": aid, "mbid": a["release_id"], "albumartist": a["albumartist"],
        "album": a["album"], "dir": a["folder"], "tracks": wholes.summary(a)["tracks"], "whole": True,
        "formats": ",".join(sorted({i.format for i in items})), "wave": "", "wave_folder": a["artist_folder"],
        "intake": False, "source": "whole discs", "paths": paths, "q": list(q), "quality": quality_text(q),
        "rate": rate_of(items),
    }  # fmt: skip


def copy_of(conn, lib, album_id: int | None) -> dict | None:
    """An album of the library as `describe` gives it, whichever kind it is."""
    if album_id is None:
        return None
    if wholes.is_whole(album_id):
        a = wholes.get(conn, album_id)
        return describe_whole(a) if a else None
    a = lib.get_album(album_id)
    return describe(a) if a is not None else None


def copies_of(conn, lib, mbid: str) -> list[dict]:
    return [describe(a) for a in _albums_of(lib, mbid)] + [describe_whole(a) for a in wholes.by_release(conn, mbid)]


def describe_folder(folder: str, copy_id: str, card: str = "") -> dict:
    """A refused candidate: the audio files in its inbox folder."""
    from mediafile import MediaFile

    files = picks.audio_files(folder)
    items = []
    for f in files:
        try:
            items.append(MediaFile(f))
        except Exception:  # noqa: BLE001 -- a file that does not read counts for tracks only
            continue
    q = quality(items) if items else (0, 0)
    return {
        "id": copy_id, "card": card, "albumartist": "", "album": os.path.basename(folder), "dir": folder,
        "tracks": len(files), "formats": ",".join(sorted({i.format for i in items if i.format})), "wave": "",
        "wave_folder": "", "intake": False, "source": REFUSED_PICK, "paths": files, "q": list(q),
        "quality": quality_text(q), "rate": rate_of(items),
    }  # fmt: skip


def hashes(paths: list[str]) -> list[str] | None:
    out = []
    for p in paths:
        if not os.path.exists(p):
            return None
        out.append(":".join(audio_hash(p)))
    return sorted(out)


def pcm(paths: list[str]) -> list[str]:
    return sorted(pcm_md5(p) or f"error:{p}" for p in paths)


def same_audio(d: dict, keep: dict) -> str:
    """How two copies' audio is the same: "bytes" (the same audio hash),
    "pcm" (two lossless formats, the same decoded audio: FLAC beside its ALAC
    conversion), or "" (not the same)."""
    if d["hash"] == keep["hash"]:
        return "bytes"
    formats = set(d["formats"].split(",")) | set(keep["formats"].split(","))
    if formats <= LOSSLESS and d["tracks"] == keep["tracks"]:
        for x in (d, keep):
            if "pcm" not in x:
                x["pcm"] = pcm(x["paths"])
        if d["pcm"] == keep["pcm"]:
            return "pcm"
    return ""


def apart(ds: list[dict]) -> bool:
    """No disc is in two of them: the parts of one album (a disc that came
    in later, on its own), not copies of it. False when one's discs are not
    known."""
    discs = [n for d in ds for n in d.get("discs") or []]
    return all(d.get("discs") for d in ds) and len(discs) == len(set(discs))


def lacks(keep: dict, d: dict) -> list[int]:
    """The discs of `d` the kept copy has not; [] when either's are not known."""
    return sorted(set(d.get("discs") or []) - set(keep["discs"])) if keep.get("discs") else []


def load_annotations(path: str | None, library_dir: str) -> dict[str, str]:
    """Navidrome annotations: a TSV of path (under the library), starred,
    play_count, rating, exported from Navidrome's database. {abs path: note}."""
    out: dict[str, str] = {}
    if not path or not os.path.exists(path):
        return out
    with open(path, encoding="utf-8") as fh:
        for r in csv.reader(fh, delimiter="\t"):
            if len(r) >= 4 and r[0] != "path":
                note = ", ".join(x for x in (
                    "starred" if r[1] not in ("", "0") else "",
                    f"{r[2]} plays" if r[2] not in ("", "0") else "",
                    f"rated {r[3]}" if r[3] not in ("", "0") else "") if x)  # fmt: skip
                if note:
                    out[os.path.join(library_dir, r[0])] = note
    return out


def keeper(ds: list[dict]) -> dict:
    """An intake copy; else the best quality (lossless over lossy, more
    bits, higher bitrate); else FLAC over another lossless format (an ALAC
    beside its FLAC is a conversion); else no %aunique suffix; else the
    oldest."""

    def rank(d):
        f = set(d["formats"].split(","))
        return (not d["intake"], -d["q"][0], -d["q"][1], f != {"FLAC"},
                bool(AUNIQUE.search(os.path.basename(d["dir"]))), d.get("album_id") or 0)  # fmt: skip

    return min(ds, key=rank)


def judge(ds: list[dict], annotations: dict[str, str]) -> dict:
    """The copy that stays; every other copy gets its verdict and note."""
    keep = keeper(ds)
    keep.update(verdict="keep", note="", match=keep["tracks"])
    for d in ds:
        if d is keep:
            continue
        notes = []
        same = ""
        if d["hash"] is None or keep["hash"] is None:
            verdict = "hold"
            notes.append("a file is missing")
        elif same := same_audio(d, keep):
            verdict = "identical"
            if same == "pcm":
                notes.append(f"same decoded audio, {d['formats']} vs kept {keep['formats']}")
        elif gone := lacks(keep, d):
            verdict = "different"
            notes.append(f"disc {', '.join(map(str, gone))} is not in the kept copy")
        elif better(keep["q"], d["q"]) and keep["tracks"] >= d["tracks"]:
            # the kept copy is clearly better and has every track: this one goes
            verdict = "upgrade"
            notes.append(f"{d['formats']} replaced by kept {keep['formats']}")
        else:
            verdict = "different"
            n = len(set(d["hash"]) & set(keep["hash"]))
            if d.get("whole") or keep.get("whole"):
                notes.append(f"{d['formats']} vs kept {keep['formats']}; a whole disc's audio is not compared"
                             " with tracks")  # fmt: skip
            else:
                notes.append(f"{d['formats']} vs kept {keep['formats']}; {n} of {d['tracks']} tracks' audio also"
                             f" in the kept copy")  # fmt: skip
        if d["intake"]:
            verdict, notes = "hold", notes + ["intake copy: never moved"]
        ann = {p: annotations[p] for p in d["paths"] if p in annotations}
        if ann and verdict in ("identical", "upgrade"):
            verdict = "hold"
            notes.append(f"{len(ann)} tracks with Navidrome annotations: carry them over first")
        if verdict in ("identical", "upgrade") and os.path.normpath(d["dir"]) == os.path.normpath(keep["dir"]):
            verdict = "hold"
            notes.append("both albums in one folder")
        d["verdict"], d["note"], d["annotations"] = verdict, "; ".join(notes), len(ann)
        d["match"] = d["tracks"] if same else len(set(d["hash"] or []) & set(keep["hash"] or []))
    return keep


def stored(d: dict) -> dict:
    """A copy as the row keeps it: its paths and decoded-audio hashes left out."""
    out = {k: v for k, v in d.items() if k not in ("paths", "pcm")}
    out["hash"] = d.get("hash") or []
    return out


def row_verdict(extras: list[dict]) -> str:
    return "+".join(v for v in ORDER if any(d.get("verdict") == v for d in extras))


def row_state(extras: list[dict]) -> str:
    vs = {d.get("verdict") for d in extras}
    if "different" in vs:
        return "open"
    if vs & {"identical", "upgrade"}:
        return "ready"
    return "hold"


# --- the rows ------------------------------------------------------------------------


def get(conn, row_id: int):
    return conn.execute("SELECT * FROM doubles WHERE id = ?", (row_id,)).fetchone()


def view(row, full: bool = True) -> dict:
    d = {k: row[k] for k in row.keys() if k not in ("copies", "decision")}
    d["copies"] = json.loads(row["copies"] or "[]")
    d["decision"] = json.loads(row["decision"] or "{}")
    for c in d["copies"]:
        c["hashes"] = len(c.get("hash") or [])
        if not full:
            c.pop("hash", None)
    best = next((c for c in d["copies"] if c.get("better")), None)
    d["better"] = {"id": best["id"], "why": best["better"]} if best else None
    d["compared"] = bool(d["copies"]) and all(c.get("checks") for c in d["copies"])
    d["compare_note"] = next((c["checks"].get("verdict") for c in d["copies"] if c.get("checks")), None) or []
    first = next((c for c in d["copies"] if c.get("albumartist")), d["copies"][0] if d["copies"] else {})
    d["title"] = f"{first.get('albumartist', '')} – {first.get('album', '')}".strip(" –")
    return d


CHECKED = ("checks", "better")


def carry_checks(old: list[dict], new: list[dict]) -> None:
    """A copy's comparison stays while its audio does (the same id and
    hashes); with any copy changed, none does: `better` is relative."""
    was = {c["id"]: c for c in old}
    if {c["id"] for c in new} != set(was) or any((was[c["id"]].get("hash") or []) != (c.get("hash") or [])
                                                  for c in new):  # fmt: skip
        return
    for c in new:
        for k in CHECKED:
            if k in was[c["id"]]:
                c[k] = was[c["id"]][k]


def save(conn, mbid: str, source: str, copies: list[dict], verdict: str, keep: str, note: str,
         state: str) -> str:  # fmt: skip
    """Insert or update the release's row of this source: 'new', 'updated',
    'same', or 'decided' (a person's decision stands; the row is left)."""
    row = conn.execute("SELECT * FROM doubles WHERE mbid = ? AND source = ? ORDER BY id DESC LIMIT 1",
                       (mbid, source)).fetchone()  # fmt: skip
    if row is not None:
        carry_checks(json.loads(row["copies"] or "[]"), copies)
    data = json.dumps(copies, ensure_ascii=False)
    if row is not None and row["state"] in ("decided", "kept"):
        return "decided"
    if row is not None and row["state"] in (*OPEN, "gone"):
        if (row["copies"], row["verdict"], row["keep"], row["note"], row["state"]) == (data, verdict, keep, note,
                                                                                        state):  # fmt: skip
            return "same"
        conn.execute(
            "UPDATE doubles SET copies = ?, verdict = ?, keep = ?, note = ?, state = ?, version = version + 1,"
            " updated = ? WHERE id = ?",
            (data, verdict, keep, note, state, db.now(), row["id"]),
        )
        return "updated"
    conn.execute(
        "INSERT INTO doubles (mbid, source, copies, verdict, keep, note, state, updated)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (mbid, source, data, verdict, keep, note, state, db.now()),
    )
    return "new"


# --- the plan --------------------------------------------------------------------------


def groups(conn, lib) -> list[str]:
    """The releases on two or more albums."""
    by = Counter(a.mb_albumid for a in lib.albums("mb_albumid::.+"))
    by.update(a["release_id"] for a in wholes.all_there(conn) if a["release_id"])
    return sorted(k for k, n in by.items() if n > 1)


def touches(ds: list[dict], artist: str | None, library_dir: str) -> bool:
    if not artist:
        return True
    root = os.path.join(library_dir, artist) + os.sep
    return any(d["wave_folder"] == artist or d["dir"].startswith(root) for d in ds)


def plan(conn, settings, artist: str | None = None, annotations: str | None = None, stopping=lambda: False) -> dict:
    """Every release on 2+ albums (or those touching one artist folder), and
    the refused picks: their rows in `doubles`. Counts by verdict."""
    from .pipeline import work_dir

    lib = open_library(settings)
    library_dir = str(settings.library_dir or "")
    ann_path = annotations or os.path.join(work_dir(settings), "doubles", "navidrome-annotations.tsv")
    ann = load_annotations(ann_path, library_dir)
    origins = compare.Origins(settings)
    c: Counter = Counter()
    seen = set()
    for i, mbid in enumerate(groups(conn, lib)):
        if i and stopping():
            raise tasks.Interrupted()
        ds = copies_of(conn, lib, mbid)
        if apart(ds) or not touches(ds, artist, library_dir):
            continue
        seen.add(mbid)
        for d in ds:
            d["hash"] = hashes(d["paths"])
            d["origin"] = origins.of_paths(d["paths"])
        keep = judge(ds, ann)
        extras = [d for d in ds if d is not keep]
        for d in extras:
            c[d["verdict"]] += 1
        note = "; ".join(f"album {d['album_id']}: {d['note']}" for d in extras if d["note"])
        what = save(conn, mbid, "plan", [stored(d) for d in ds], row_verdict(extras), keep["id"], note,
                    row_state(extras))  # fmt: skip
        c[f"rows {what}"] += 1
        c["releases"] += 1
    if not artist:
        c["rows gone"] += _gone(conn, "plan", seen)
    refused = refused_rows(conn, settings, lib, artist, origins)
    c.update(refused)
    tasks.event(conn, "doubles planned", artist=artist, counts=dict(c))
    return dict(sorted(c.items()))


def _gone(conn, source: str, seen: set[str]) -> int:
    n = 0
    for r in conn.execute("SELECT id, mbid FROM doubles WHERE source = ? AND state IN ('open', 'ready', 'hold')",
                          (source,)).fetchall():  # fmt: skip
        if r["mbid"] not in seen:
            conn.execute("UPDATE doubles SET state = 'gone', version = version + 1, updated = ? WHERE id = ?",
                         (db.now(), r["id"]))  # fmt: skip
            n += 1
    return n


# --- refused picks ---------------------------------------------------------------------------


ALBUM_IDS = re.compile(r"\balbum (-?\d+)\b")


def _refused_cards(conn, artist: str | None) -> list[dict]:
    rows = conn.execute(
        """SELECT a.id, a.folder, a.artist_folder, p.kind, p.value,
                  (SELECT detail FROM results r WHERE r.album_id = a.id ORDER BY r.id DESC LIMIT 1) AS detail
           FROM albums a LEFT JOIN picks p ON p.album_id = a.id WHERE a.status = 'double' ORDER BY a.folder"""
    ).fetchall()
    out = []
    for r in rows:
        if artist and r["artist_folder"] != artist and os.sep + artist + os.sep not in r["folder"] + os.sep:
            continue
        out.append({"card": r["id"], "folder": r["folder"], "mbid": r["value"] if r["kind"] == "release" else "",
                    "albums": ALBUM_IDS.findall(r["detail"] or "")})  # fmt: skip
    return out


def _refused_tsv(conn, settings, artist: str | None) -> list[dict]:
    """The rows of each artist's beets/doubles-refused.tsv: time, folders
    ("; "), mbid, artist - album, album ids, what, refused|upgrade, quality."""
    from .pipeline import work_dir
    from .review import album_id

    root = work_dir(settings)
    names = [artist] if artist else (sorted(os.listdir(root)) if os.path.isdir(root) else [])
    out = []
    for name in names:
        path = os.path.join(root, name, "beets", "doubles-refused.tsv")
        for r in picks.read_tsv(path):
            if len(r) < 7 or r[6] != "refused" or not r[2]:
                continue
            for folder in r[1].split("; "):
                if not os.path.isdir(folder):
                    continue  # moved or imported since: nothing to decide
                card = conn.execute("SELECT id, status FROM albums WHERE id = ?", (album_id(folder),)).fetchone()
                if card is not None and card["status"] != "double":
                    continue  # the card went on (a decision, an import of another release)
                out.append({"card": card["id"] if card else "", "folder": folder, "mbid": r[2],
                            "albums": [x for x in r[4].split(",") if x.strip()]})  # fmt: skip
    return out


def refused_rows(conn, settings, lib, artist: str | None = None, origins=None) -> Counter:
    """The refused picks as rows of source 'refused': per release, the
    library's copies and each candidate. Never queues anything."""
    c: Counter = Counter()
    origins = origins or compare.Origins(settings)
    by: dict[str, dict[str, dict]] = defaultdict(dict)
    for x in _refused_cards(conn, artist) + _refused_tsv(conn, settings, artist):
        mbid = x["mbid"]
        if not mbid:
            for aid in x["albums"]:
                a = copy_of(conn, lib, int(aid))
                if a is not None and a["mbid"]:
                    mbid = a["mbid"]
                    break
        if not mbid:
            c["refused picks without a release"] += 1
            continue
        cid = f"card:{x['card']}" if x["card"] else "folder:" + hashlib.md5(x["folder"].encode()).hexdigest()[:16]
        by[mbid].setdefault(cid, x)
    for mbid, cands in sorted(by.items()):
        lib_copies = copies_of(conn, lib, mbid)
        for d in lib_copies:
            d["hash"] = hashes(d["paths"])
            d["origin"] = origins.of_paths(d["paths"])
        keep = keeper(lib_copies) if lib_copies else None
        for d in lib_copies:
            d.update(verdict="keep" if d is keep else "library", note="", match=d["tracks"] if d is keep else 0)
        copies = list(lib_copies)
        notes = []
        for cid, x in cands.items():
            d = describe_folder(x["folder"], cid, x["card"])
            d["hash"] = hashes(d["paths"])
            d["origin"] = origins.of_folder(x["folder"])
            d["verdict"] = "refused"
            if keep is None:
                d["match"], d["note"] = 0, "no album of this release in the library any more"
            else:
                same = same_audio(d, keep) if d["hash"] is not None and keep["hash"] is not None else ""
                d["match"] = d["tracks"] if same else len(set(d["hash"] or []) & set(keep["hash"] or []))
                d["note"] = (f"{d['formats'] or '?'} {d['quality']} vs library {keep['formats']} {keep['quality']};"
                             f" {d['match']} of {d['tracks']} tracks' audio also in the library copy"
                             + ("; the same audio" if same else ""))  # fmt: skip
                if better(d["q"], keep["q"]) and d["tracks"] >= keep["tracks"]:
                    d["note"] += "; clearly better than the library's"
            copies.append(d)
            notes.append(d["note"])
            c["refused candidates"] += 1
        what = save(conn, mbid, "refused", [stored(d) for d in copies], "refused", keep["id"] if keep else "",
                    "; ".join(notes), "open")  # fmt: skip
        c[f"rows {what}"] += 1
    if not artist:
        c["rows gone"] += _gone(conn, "refused", set(by))
    return c


def step_plan(run: tasks.Run) -> dict:
    return plan(run.conn, run.settings, run.args.get("artist") or None, run.args.get("annotations"), run.stopping)


tasks.kind("doubles-plan", [("plan", step_plan)])


def compared(row) -> bool:
    return all(c.get("checks") for c in json.loads(row["copies"] or "[]"))


def compare_rows(conn, settings, row_id: int | None = None, again: bool = False, stopping=lambda: False) -> dict:
    """The copies of one row (or of every open row not compared yet) side
    by side: origin, checks and the better copy, written into the row.
    Reads the audio only; moves nothing."""
    if row_id is not None:
        rows = [r for r in [get(conn, row_id)] if r is not None]
        if not rows:
            raise tasks.Stopped(f"no double {row_id}")
    else:
        rows = conn.execute("SELECT * FROM doubles WHERE state IN ('open', 'ready', 'hold') ORDER BY id").fetchall()
    c: Counter = Counter()
    for r in rows:
        if not again and row_id is None and compared(r):
            c["already compared"] += 1
            continue
        if any(x.get("whole") for x in json.loads(r["copies"] or "[]")):
            if row_id is not None:
                raise tasks.Stopped("a whole disc is not compared with tracks by its sound: go by the formats")
            c["whole discs, not compared"] += 1
            continue
        copies = compare.compare(settings, json.loads(r["copies"] or "[]"), r["keep"], stopping)
        conn.execute("UPDATE doubles SET copies = ?, version = version + 1, updated = ? WHERE id = ?",
                     (json.dumps(copies, ensure_ascii=False), db.now(), r["id"]))  # fmt: skip
        c["compared"] += 1
        c["a better copy" if any(x.get("better") for x in copies) else "no better copy"] += 1
    tasks.event(conn, "doubles compared", row=row_id, counts=dict(c))
    return dict(sorted(c.items()))


def step_compare(run: tasks.Run) -> dict:
    row = run.args.get("row")
    return compare_rows(run.conn, run.settings, int(row) if row is not None else None, bool(run.args.get("again")),
                        run.stopping)  # fmt: skip


tasks.kind("doubles-compare", [("compare", step_compare)])


# --- a person's decision -----------------------------------------------------------------------


def decide(conn, row_id: int, version: int, keep: list[str] | str, who: str = "", note: str = "",
           dry_run: bool = False) -> dict:  # fmt: skip
    """Keep these copies (or "all"); the rest is dropped. Keeping a refused
    candidate queues its card's import with keep_double; a dropped album of
    the library waits for its quarantine plan (`plan the quarantine`)."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = get(conn, row_id)
        if row is None:
            raise Refused("no-such-double", f"no double {row_id}", 404)
        if row["version"] != version:
            raise Refused("version-changed", f"the double changed: version {row['version']}, not {version}",
                          version=row["version"])  # fmt: skip
        if row["state"] not in (*OPEN, "decided", "kept"):
            raise Refused("not-open", f"the double is {row['state']}: nothing to decide")
        copies = json.loads(row["copies"])
        ids = [c["id"] for c in copies]
        keep_ids = list(ids) if keep == "all" else [str(x) for x in keep]
        unknown = [x for x in keep_ids if x not in ids]
        if unknown or not keep_ids:
            raise Refused("bad-decision", f"keep one or more of {', '.join(ids)}, or all"
                          + (f" (not a copy: {', '.join(unknown)})" if unknown else ""), 422)  # fmt: skip
        drop = [c for c in copies if c["id"] not in keep_ids]
        if any(c.get("intake") for c in drop):
            raise Refused("intake-copy", "an intake copy is never moved: keep it", 422)
        library_drop = [c for c in drop if c["id"].startswith("album:")]
        state = "decided" if library_drop else "kept"
        decision = {"kind": "keep", "keep": keep_ids, "drop": [c["id"] for c in drop], "note": note[:500]}
        actions = []
        kept_cands = [c for c in copies if c["id"] in keep_ids and c.get("source") == REFUSED_PICK]
        cards = [c["card"] for c in kept_cands if c.get("card")]
        for c in kept_cands:
            if not c.get("card"):
                actions.append(f"no review card for {c['dir']}: the decision is recorded; import it from the inbox")
        if cards:
            if not dry_run:
                decision["import_task"] = picks.queue(conn, cards, who=who, keep_double=True)
            actions.append(f"the import of {len(cards)} refused card(s) is queued with the doubles guard off")
        if library_drop:
            actions.append(f"plan the quarantine of {len(library_drop)} album(s): POST /api/v1/doubles/{row_id}"
                           "/quarantine; a person runs it on /deletes")  # fmt: skip
        if dry_run:
            conn.execute("ROLLBACK")
            return {"dry_run": True, "double": row_id, "decision": decision, "state": state, "actions": actions}
        conn.execute(
            "UPDATE doubles SET decision = ?, decided_by = ?, decided_at = ?, state = ?, version = version + 1,"
            " updated = ? WHERE id = ?",
            (json.dumps(decision, ensure_ascii=False), who, db.now(), state, db.now(), row_id),
        )
        tasks.event(conn, "doubles decision", who, double=row_id, mbid=row["mbid"], keep=keep_ids,
                    drop=decision["drop"])  # fmt: skip
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    out = view(get(conn, row_id), full=False)
    out["actions"] = actions
    return out


# --- doubles-quarantine: a delete kind (rule 5: a move into a quarantine needs a person) ----------


def quarantine_root(settings) -> str:
    return os.path.join(str(settings.music_root), QUARANTINE)


def _files(folder: str) -> list[dict]:
    out = []
    for dp, _, fns in os.walk(folder):
        for n in sorted(fns):
            p = os.path.join(dp, n)
            out.append({"path": p, "size": os.lstat(p).st_size})
    return out


def _drops(conn, lib, row, checks: list[str]) -> list[tuple[dict, int | None, str]]:
    """(copy to drop, kept album id, why) for one row."""
    copies = {c["id"]: c for c in json.loads(row["copies"])}
    decision = json.loads(row["decision"] or "{}")
    if row["state"] == "decided" and decision.get("kind") == "keep":
        drop = [copies[x] for x in decision.get("drop", []) if x.startswith("album:") and x in copies]
        drop_ids = {c["album_id"] for c in drop}
        kept = [int(x.split(":")[1]) for x in decision.get("keep", []) if x.startswith("album:")]
        kept = [k for k in kept if copy_of(conn, lib, k) is not None]
        if not kept:  # a kept candidate: its import is the album that stays
            kept = [d["album_id"] for d in copies_of(conn, lib, row["mbid"]) if d["album_id"] not in drop_ids]
        if not kept:
            checks.append(f"double {row['id']}: the kept copy is not in the library yet"
                          + (f" (import task {decision['import_task']})" if decision.get("import_task") else "")
                          + ": plan again once it is")  # fmt: skip
            return []
        return [(c, kept[0], "your pick") for c in drop]
    if row["state"] == "ready":
        keep_id = int(row["keep"].split(":")[1]) if row["keep"].startswith("album:") else None
        return [(c, keep_id, c["verdict"]) for c in copies.values() if c.get("verdict") in ("identical", "upgrade")]
    checks.append(f"double {row['id']}: {row['state']}, nothing to move (a person decides first)")
    return []


def plan_quarantine(conn, settings, target: str) -> dict:
    """target: a double's id, or "ready" (every row whose identical or
    upgrade copies can go without a decision)."""
    if target == "ready":
        rows = conn.execute("SELECT * FROM doubles WHERE state = 'ready' ORDER BY id").fetchall()
    elif target.isdigit() and get(conn, int(target)) is not None:
        rows = [get(conn, int(target))]
    else:
        return {"summary": f"{target}: not a double (a row id, or ready)", "rows": []}
    lib = open_library(settings)
    library_dir = str(settings.library_dir or "")
    qroot = quarantine_root(settings)
    moves, brows, checks, seen = [], [], [], set()
    for row in rows:
        for c, keep_id, why in _drops(conn, lib, row, checks):
            aid = c["album_id"]
            d, kd = copy_of(conn, lib, aid), copy_of(conn, lib, keep_id or None)
            if d is None:
                checks.append(f"album {aid}: no longer in the library, skipped")
                continue
            if d["intake"]:
                checks.append(f"album {aid}: an intake copy, never moved")
            elif kd is None or keep_id == aid:
                checks.append(f"album {aid}: no copy would be left, skipped")
            elif c.get("dir") and os.path.normpath(d["dir"]) != os.path.normpath(c["dir"]):
                checks.append(f"album {aid}: changed since the doubles plan, skipped")
            elif d["mbid"] != (c.get("mbid") or row["mbid"]):  # a split row's copies are of two releases
                checks.append(f"album {aid}: not of release {c.get('mbid') or row['mbid']}, skipped")
            elif not library_dir or not picks.under(d["dir"], library_dir) or d["dir"] == library_dir:
                checks.append(f"album {aid}: {d['dir']} is not under the library, skipped")
            elif set(picks.audio_files(d["dir"])) - set(d["paths"]):
                n = len(set(picks.audio_files(d["dir"])) - set(d["paths"]))
                checks.append(f"album {aid}: {d['dir']} also holds {n} other audio files, skipped")
            elif d["dir"] in seen:
                continue
            else:
                dst = os.path.join(qroot, os.path.relpath(d["dir"], library_dir))
                if os.path.exists(dst):
                    checks.append(f"album {aid}: {dst} exists, skipped")
                    continue
                seen.add(d["dir"])
                files = _files(d["dir"])
                moves.append({"from": d["dir"], "to": dst, "album_id": aid, "mbid": row["mbid"], "kept_album": keep_id,
                              "kept_dir": kd["dir"], "why": why, "double": row["id"], "files": files,
                              "bytes": sum(f["size"] for f in files)})  # fmt: skip
                brows.append({"album_id": aid, "albumartist": d["albumartist"], "album": d["album"], "path": d["dir"]})
    gb = sum(m["bytes"] for m in moves) / 1e9
    return {"summary": f"{len(moves)} album folders ({gb:.2f} GB) move to {qroot}; their beets rows go"
                       " (no file is deleted)",
            "rows": brows, "moves": moves, "checks": checks, "files": []}  # fmt: skip


def run_quarantine(conn, settings, row, plan_: dict) -> dict:
    from .pipeline import work_dir

    lib = open_library(settings)
    library_dir = str(settings.library_dir or "")
    changed = []
    for m in plan_.get("moves", []):
        d = copy_of(conn, lib, m["album_id"])
        if d is None or os.path.normpath(d["dir"]) != os.path.normpath(m["from"]):
            changed.append(f"album {m['album_id']} moved or gone")
        elif copy_of(conn, lib, m["kept_album"]) is None:
            changed.append(f"kept album {m['kept_album']} gone")
        elif os.path.exists(m["to"]):
            changed.append(f"{m['to']} exists")
        elif sorted((f["path"], f["size"]) for f in _files(m["from"])) != sorted(
            (f["path"], f["size"]) for f in m["files"]
        ):
            changed.append(f"files changed in {m['from']}")
    if changed:
        raise tasks.Stopped(f"changed since the plan, nothing moved: {'; '.join(changed[:10])}")
    logp = os.path.join(work_dir(settings), "doubles", "quarantined.tsv")
    n = files = nbytes = 0
    for m in plan_.get("moves", []):
        picks.makedirs_as(os.path.dirname(m["to"]))
        os.rename(m["from"], m["to"])
        if wholes.is_whole(m["album_id"]):
            wholes.set_state(conn, m["album_id"], "quarantined")
        else:
            a = lib.get_album(m["album_id"])
            with lib.transaction():
                for i in a.items():
                    i.remove(delete=False, with_album=False)
                a.remove(delete=False, with_items=False)
        new = not os.path.exists(logp)
        rows = [LOG_HEADER] if new else []
        rows.append([db.now(), "album", m["from"], m["to"], m["mbid"], m["album_id"], m["kept_album"],
                     m["kept_dir"], m["why"]])  # fmt: skip
        picks.append_tsv(logp, rows)
        parent = os.path.dirname(m["from"])
        if parent != library_dir and os.path.isdir(parent) and not os.listdir(parent):
            os.rmdir(parent)
        n += 1
        files += len(m["files"])
        nbytes += m["bytes"]
    return {"moved": n, "rows": n, "files": files, "bytes": nbytes}


def after_quarantine(conn, settings, row, plan_: dict, result: dict) -> None:
    by: dict[int, list[dict]] = defaultdict(list)
    for m in plan_.get("moves", []):
        by[int(m["double"])].append(m)
        tasks.enqueue(conn, "delete-plan", {"kind": "doubles-free", "target": m["to"]}, who=row["ran_by"])
    for did, moves in by.items():
        r = get(conn, did)
        copies = json.loads(r["copies"])
        to = {f"album:{m['album_id']}": m["to"] for m in moves}
        for c in copies:
            if c["id"] in to:
                c["quarantined_to"] = to[c["id"]]
        conn.execute("UPDATE doubles SET copies = ?, state = 'quarantined', version = version + 1, updated = ?"
                     " WHERE id = ?", (json.dumps(copies, ensure_ascii=False), db.now(), did))  # fmt: skip


deletes.kind("doubles-quarantine", plan_quarantine, run=run_quarantine, after=after_quarantine)


# --- doubles-free: a quarantined folder whose audio is all in the kept copy ---------------------


def _log_row(settings, folder: str) -> dict | None:
    from .pipeline import work_dir

    path = os.path.join(work_dir(settings), "doubles", "quarantined.tsv")
    found = None
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            for r in csv.DictReader(fh, delimiter="\t"):
                if os.path.normpath(r.get("to") or "") == folder:
                    found = r
    return found


def plan_free(conn, settings, target: str) -> dict:
    qroot = quarantine_root(settings)
    folder = os.path.normpath(target)
    if not picks.under(folder, qroot) or folder == qroot:
        return {"summary": f"{target}: not a folder under {qroot}", "files": []}
    if not os.path.isdir(folder):
        return {"summary": f"{folder}: not there (freed already?)", "files": []}
    if not picks.under(os.path.realpath(folder), os.path.realpath(qroot)):
        return {"summary": f"{folder}: leads out of {qroot}", "files": []}
    r = _log_row(settings, folder)
    if r is None:
        return {"summary": f"{folder}: not in quarantined.tsv", "files": []}
    lib = open_library(settings)
    kept_id = r.get("kept_album") or ""
    kept = copy_of(conn, lib, int(kept_id)) if kept_id.lstrip("-").isdigit() else None
    if kept is None:
        return {"summary": f"{folder}: kept album {r.get('kept_album')} is gone: the folder stays", "files": []}
    kept_paths = [p for p in kept["paths"] if os.path.exists(p)]
    have = {":".join(audio_hash(p)) for p in kept_paths}
    q = picks.audio_files(folder)
    bad = [p for p in q if ":".join(audio_hash(p)) not in have]
    why = r.get("why") or ""
    checks = []
    if bad and why == "identical":
        # two lossless formats (an ALAC beside its FLAC): their own hashes
        # never match, the decoded audio does, as in the plan
        kept_pcm = {pcm_md5(p) for p in kept_paths}
        bad = [p for p in bad if pcm_md5(p) not in kept_pcm]
        if not bad:
            checks.append("the same decoded audio as the kept copy")
    if bad and why == "your pick":
        checks.append(f"{len(bad)} files' audio is not in the kept copy: a person chose to drop this copy")
        bad = []
    tracks = kept["tracks"] if kept.get("whole") and len(kept_paths) == len(kept["paths"]) else len(have)
    gone_id, need = r.get("removed_album") or "", len(q)
    if gone_id.startswith("-") and (disc := wholes.any_state(conn, int(gone_id))):
        need = wholes.summary(disc)["tracks"]  # its files are whole discs
    if bad and why == "upgrade" and tracks >= need:
        checks.append(f"an upgrade: the kept copy has every track ({tracks} for {need})")
        bad = []
    if bad:
        return {"summary": f"{folder}: {len(bad)} of {len(q)} audio files are not in the kept copy: it stays",
                "files": [], "checks": [f"not in the kept album {kept_id}: {p}" for p in bad[:50]]}  # fmt: skip
    files = _files(folder)
    dirs = [dp for dp, _, _ in os.walk(folder)]
    p = os.path.dirname(folder)
    while p != qroot and picks.under(p, qroot):
        dirs.append(p)  # removed only when empty
        p = os.path.dirname(p)
    checks.insert(0, f"{len(q) - len(bad)} audio files checked against the kept album {kept_id}"
                     f" ({kept["dir"]}); quarantined as {why or '?'}")  # fmt: skip
    gb = sum(f["size"] for f in files) / 1e9
    return {"summary": f"{folder}: {len(files)} files, {gb:.2f} GB", "files": files, "dirs": dirs, "checks": checks,
            "folder": folder, "kept_album": kept["album_id"]}  # fmt: skip


def after_free(conn, settings, row, plan_: dict, result: dict) -> None:
    folder = plan_.get("folder")
    for r in conn.execute("SELECT * FROM doubles WHERE state = 'quarantined'").fetchall():
        copies = json.loads(r["copies"])
        hit = [c for c in copies if c.get("quarantined_to") == folder]
        if not hit:
            continue
        for c in hit:
            c["freed"] = True
        state = "freed" if all(c.get("freed") for c in copies if c.get("quarantined_to")) else "quarantined"
        conn.execute("UPDATE doubles SET copies = ?, state = ?, version = version + 1, updated = ? WHERE id = ?",
                     (json.dumps(copies, ensure_ascii=False), state, db.now(), r["id"]))  # fmt: skip


deletes.kind("doubles-free", plan_free, after=after_free)


# --- an earlier tool's state ------------------------------------------------------------------------


def _dict_rows(path: str) -> list[dict]:
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as fh:
        return list(csv.DictReader(fh, delimiter="\t"))


def import_doubles(conn, settings, work: str, apply: bool = False, who: str = "") -> dict:
    """<work>/doubles/quarantined.tsv: a doubles-free plan queued per
    quarantined folder still there (its rows appended to this app's log when
    that is another file); resolve.tsv's `different` rows: open decisions
    (one row per release, source 'import'), with doubles.tsv's details."""
    from .pipeline import work_dir

    c: Counter = Counter()
    src = os.path.join(work, "doubles")
    qrows = [r for r in _dict_rows(os.path.join(src, "quarantined.tsv")) if r.get("event") == "album" and r.get("to")]
    c["quarantined.tsv rows"] = len(qrows)
    mine = os.path.join(work_dir(settings), "doubles", "quarantined.tsv")
    if os.path.realpath(mine) != os.path.realpath(os.path.join(src, "quarantined.tsv")):
        have = {(r.get("from"), r.get("to")) for r in _dict_rows(mine)}
        add = [r for r in qrows if (r.get("from"), r.get("to")) not in have]
        c["rows appended to this app's quarantined.tsv"] = len(add)
        if apply and add:
            rows = [] if os.path.exists(mine) else [LOG_HEADER]
            picks.append_tsv(mine, rows + [[r.get(k, "") for k in LOG_HEADER] for r in add])
    folders = list(dict.fromkeys(os.path.normpath(r["to"]) for r in qrows))
    for f in folders:
        if not os.path.isdir(f):
            c["quarantined folders not there (freed)"] += 1
            continue
        busy = conn.execute(
            "SELECT 1 FROM deletes WHERE kind = 'doubles-free' AND target = ? AND state IN ('planned', 'running')"
            " UNION SELECT 1 FROM tasks WHERE kind = 'delete-plan' AND state IN ('queued', 'running')"
            " AND json_extract(args, '$.target') = ?",
            (f, f),
        ).fetchone()
        if busy:
            c["doubles-free planned already"] += 1
            continue
        c["doubles-free plans queued"] += 1
        if apply:
            tasks.enqueue(conn, "delete-plan", {"kind": "doubles-free", "target": f}, who=who)
    info = {r["album_id"]: r for r in _dict_rows(os.path.join(src, "doubles.tsv")) if r.get("album_id")}
    by: dict[str, list[dict]] = defaultdict(list)
    for r in _dict_rows(os.path.join(src, "resolve.tsv")):
        if r.get("verdict") == "different" and r.get("mbid"):
            by[r["mbid"]].append(r)
    for mbid, rs in sorted(by.items()):
        if conn.execute("SELECT 1 FROM doubles WHERE mbid = ? AND state != 'gone'", (mbid,)).fetchone():
            c["decisions there already"] += 1
            continue
        c["open decisions"] += 1
        if not apply:
            continue

        def copy(aid: str, d: str, verdict: str, note: str = "", tracks: str = "", formats: str = "") -> dict:
            i = info.get(aid, {})
            intake = i.get("intake") == "lidarr"
            wave = i.get("wave", "")
            return {"id": f"album:{aid}", "album_id": int(aid), "albumartist": i.get("albumartist", ""),
                    "album": i.get("album", ""), "dir": d or i.get("dir", ""),
                    "tracks": int(tracks or i.get("tracks") or 0), "formats": formats or i.get("formats", ""),
                    "wave": wave, "wave_folder": i.get("wave_folder", ""), "intake": intake,
                    "source": "intake" if intake else (f"wave {wave}" if wave else "library"), "hash": [],
                    "verdict": verdict, "note": note, "match": None}  # fmt: skip

        k = rs[0]
        copies = [copy(k["keep_id"], k["keep_dir"], "keep")]
        copies += [copy(r["extra_id"], r["extra_dir"], "different", r.get("note", ""), r.get("tracks", ""),
                        r.get("formats", "")) for r in rs]  # fmt: skip
        note = "; ".join(f"album {r['extra_id']}: {r.get('note', '')}" for r in rs)
        save(conn, mbid, "import", copies, "different", f"album:{k['keep_id']}", note, "open")
    if apply:
        tasks.event(conn, "doubles imported", who, counts=dict(c))
    return dict(sorted(c.items()))
