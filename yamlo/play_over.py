"""Split copies of albums that play from their disc images.

An artist can be in the library as split, tagged albums and in the play
folder as whole disc images (play.py). The delete kind `split-copies` takes
the split ones out: an album's files, its folder, and its rows in beets'
database. A person reads the plan and runs it, as with every delete.

`target` is a folder of the play folder. An album of the library goes when
each of its discs is an image there:

  - the same number of tracks, each within a second of the cue's (a track 1
    ripped without its pregap counts too), or a disc of the same length to
    the cue frame, whose marks are set a few seconds apart. Another rip or a
    reissue of the disc fits as well: the audio need not be the same to the
    bit;
  - for a disc of fewer than 4 tracks, at least half the titles too;
  - an image of no lower resolution, that plays as tracks.

The plan names the image each album is replaced by (of several, the one whose
folder names the album's catalogue number, then the nearest in lengths), and
the albums of the same artists that stay. The run checks again that every image is there and
that the albums hold what they held.
"""

import os
import re
from collections import defaultdict

import mutagen

from . import deletes, doubles, navidrome, picks, play, tasks

KIND = "split-copies"
OFF = 1.0  # seconds a track may differ
DB_OFF = 20.0  # the same for beets' own lengths, which can be MusicBrainz's: worth reading the files
MARK_OFF = 15.0  # the same, on a disc of the same length
FEW = 4  # tracks: below this, lengths alone say too little


def _key(title: str) -> str:
    return re.sub(r"[\W_]+", "", (title or "").casefold())


def _resolution(path: str) -> tuple[int, int, float]:
    """(bits, rate, seconds) of an image; 16 bits where the format does not say."""
    info = mutagen.File(path).info
    return int(getattr(info, "bits_per_sample", 0) or 16), int(info.sample_rate), float(info.length)


def images(folder: str) -> list[dict]:
    """The disc images of a folder that play as tracks: {"path", "unit",
    "title", "performer", "bits", "rate", "lengths", "titles", "pregap"}."""
    out = []
    for dp, f in play.look(folder)["folders"].items():
        for i in f["images"]:
            path = os.path.join(dp, i["name"])
            bits, rate, seconds = _resolution(path)
            at = [s / play.FRAMES for _, s in i["tracks"]]
            out.append({"path": path, "unit": play._unit(dp, folder), "title": i["title"],
                        "performer": i["performer"], "bits": bits, "rate": rate, "pregap": at[0],
                        "lengths": [b - a for a, b in zip([0.0, *at[1:]], [*at[1:], seconds], strict=True)],
                        "titles": [_key(t.get("title") or "") for t, _ in i["tracks"]]})  # fmt: skip
    return out


def _seconds(track) -> float:
    """A track's length by its file."""
    try:
        return float(mutagen.File(os.fsdecode(track.path)).info.length)
    except Exception:  # noqa: BLE001 -- unreadable or gone: what beets says
        return float(track.length or 0)


def difference(tracks: list, lengths: list[float], image: dict) -> float | None:
    """How many seconds a disc's tracks (beets items, in order) are off this
    image's, summed; None when they are not the same disc."""
    if len(tracks) != len(image["lengths"]):
        return None
    if any((t.bitdepth or 0) > image["bits"] or (t.samplerate or 0) > image["rate"] for t in tracks):
        return None
    offs = [abs(got - want) for got, want in zip(lengths, image["lengths"], strict=True)]
    offs[0] = min(offs[0], abs(lengths[0] - image["lengths"][0] + image["pregap"]))
    whole = abs(sum(lengths) - sum(image["lengths"])) <= 1 / play.FRAMES
    if max(offs) > (MARK_OFF if whole else OFF):
        return None
    same = sum(_key(t.title) == title for t, title in zip(tracks, image["titles"], strict=True))
    return sum(offs) if len(tracks) >= FEW or 2 * same >= len(tracks) else None


def replaced_by(album, found: dict[str, list[dict]]) -> list[dict]:
    """The images of one album in the play folder that hold every disc of
    `album`; [] when none does."""
    discs = defaultdict(list)
    for t in album.items():
        discs[t.disc or 1].append(t)
    for tracks in discs.values():
        tracks.sort(key=lambda t: t.track)
    lengths = {d: [_seconds(t) for t in tracks] for d, tracks in discs.items()}
    number = _key(album.get("catalognum") or "")
    best: tuple[tuple[bool, float], list[dict]] | None = None
    for folder, unit in found.items():
        got, off = [], 0.0
        for disc, tracks in sorted(discs.items()):
            near = [(d, n) for n, i in enumerate(unit)
                    if i not in got and (d := difference(tracks, lengths[disc], i)) is not None]  # fmt: skip
            if not near:
                break
            got.append(unit[min(near)[1]])
            off += min(near)[0]
        else:
            named = len(number) >= FEW and number in _key(os.path.basename(folder))
            if got and (best is None or (not named, off) < best[0]):
                best = (not named, off), got
    return best[1] if best else []


def candidates(lib, found: dict[str, list[dict]], artists: set[str]) -> list[int]:
    """The albums whose files are worth reading: those of the images' artists,
    and those with a disc about like an image, track by track."""
    like = defaultdict(list)
    for unit in found.values():
        for i in unit:
            like[len(i["lengths"])].append(i["lengths"])
    discs = defaultdict(list)
    with lib.transaction() as tx:
        for album, disc, seconds in tx.query(
            "SELECT album_id, disc, length FROM items WHERE album_id IS NOT NULL ORDER BY album_id, disc, track"
        ):
            discs[album, disc].append(seconds or 0)
        ids = {r[0] for r in tx.query("SELECT id, albumartist FROM albums") if (r[1] or "").casefold() in artists}
    for (album, _), got in discs.items():
        if any(all(abs(a - b) <= DB_OFF for a, b in zip(got, want, strict=True)) for want in like[len(got)]):
            ids.add(album)
    return sorted(ids)


def _played(settings, folders: list[str]) -> str:
    """What the music server knows of the albums that go: stars and plays are lost with them."""
    nd = navidrome.from_settings(settings)
    if nd is None:
        return ""
    try:
        notes = navidrome.annotations(nd, folders, str(settings.library_dir))
    except navidrome.NavidromeError as e:
        return f"stars and plays not checked: {e}"
    if any("error" in n for n in notes):
        return "stars and plays not checked: the music server does not list its songs"
    n = {k: sum(x[k] for x in notes) for k in ("starred", "rated", "plays")}
    return f"lost with them in the music server: {n['starred']} stars, {n['rated']} ratings, {n['plays']} plays"


def plan(conn, settings, target: str) -> dict:
    row = conn.execute("SELECT state FROM plays WHERE name = ?", (target,)).fetchone()
    if not play.configured(settings) or row is None or row["state"] != "there":
        raise tasks.Stopped(f"not in the play folder: {target}")
    found: dict[str, list[dict]] = defaultdict(list)
    for i in images(os.path.join(os.path.realpath(str(settings.play_dir)), target)):
        found[i["unit"]].append(i)
    lib, top = doubles.open_library(settings), str(settings.library_dir or "")
    artists = {i["performer"].casefold() for unit in found.values() for i in unit}
    rows, files, dirs, kept, checks, stay = [], [], set(), {}, [], []
    for a in filter(None, map(lib.get_album, candidates(lib, found, artists))):
        d = doubles.describe(a)
        name = f"{d['albumartist']} - {d['album']} ({os.path.basename(d['dir'])})"
        by = replaced_by(a, found)
        if not by:
            if (d["albumartist"] or "").casefold() in artists:
                stay.append(f"stays: {name}: no image with the same tracks at its resolution")
            continue
        if d["intake"]:
            stay.append(f"stays: {name}: an intake copy")
        elif not top or not picks.under(d["dir"], top) or os.path.normpath(d["dir"]) == os.path.normpath(top):
            stay.append(f"stays: {name}: not in a folder of its own under the library")
        elif {os.path.normpath(p) for p in picks.audio_files(d["dir"])} != {os.path.normpath(p) for p in d["paths"]}:
            stay.append(f"stays: {name}: its folder does not hold exactly its files")
        else:
            rows.append({"album_id": a.id, "albumartist": d["albumartist"], "album": d["album"], "path": d["dir"]})
            files += doubles._files(d["dir"])
            up = d["dir"]
            dirs |= {dp for dp, _, _ in os.walk(up)}
            while picks.under(up, top) and os.path.normpath(up) != os.path.normpath(top):
                dirs.add(up)  # goes only when empty
                up = os.path.dirname(up)
            for i in by:
                kept[i["path"]] = os.path.getsize(i["path"])
            checks.append(f"{name}: plays from {os.path.relpath(by[0]['unit'], os.path.realpath(settings.play_dir))}")
    others = sum(not play._is_audio(os.path.basename(f["path"])) for f in files)
    if others:
        checks.insert(0, f"{others} files that are not audio go too (covers, scans): they are in the list")
    if rows and (said := _played(settings, [r["path"] for r in rows])):
        checks.insert(0, said)
    gb = sum(f["size"] for f in files) / 1e9
    return {"summary": f"{len(rows)} albums of the library ({gb:.2f} GB) that play from their disc images in {target};"
                       f" {len(stay)} stay",
            "files": files, "dirs": sorted(dirs), "rows": rows, "checks": checks + stay, "kept": kept}  # fmt: skip


def run(conn, settings, row, plan_: dict) -> dict:
    changed = [f"the image is not as it was: {p}" for p, size in plan_["kept"].items()
               if not os.path.isfile(p) or os.path.getsize(p) != size]  # fmt: skip
    lib, listed = doubles.open_library(settings), {os.path.normpath(f["path"]) for f in plan_["files"]}
    albums = []
    for r in plan_["rows"]:
        a = lib.get_album(r["album_id"])
        d = doubles.describe(a) if a else None
        if d is None or os.path.normpath(d["dir"]) != os.path.normpath(r["path"]):
            changed.append(f"album {r['album_id']} moved or gone")
        elif {os.path.normpath(f["path"]) for f in doubles._files(d["dir"])} - listed:
            changed.append(f"new files in {d['dir']}")
        else:
            albums.append(a)
    if changed:
        raise tasks.Stopped(f"changed since the plan, nothing deleted: {'; '.join(changed[:10])}")
    done = deletes.remove_listed(plan_)
    with lib.transaction():
        for a in albums:
            for i in a.items():
                i.remove(delete=False, with_album=False)
            a.remove(delete=False, with_items=False)
    return done | {"rows": len(albums)}


def after(conn, settings, row, plan_: dict, result: dict) -> None:
    navidrome.request_scan(conn, settings, who=f"delete:{row['id']}")


deletes.kind(KIND, plan, run=run, after=after)
