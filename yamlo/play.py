"""Just play: a folder put in the music server as it is, with no tagging and
no review.

Each audio file of the folder is hard-linked into the play folder
(YAMLO_PLAY_DIR) under the same relative path. The music server reads that
folder as a library of its own. A hard link takes no space, and the file is
never written, so a torrent client goes on seeding it.

Beside the links go two kinds of files of yamlo's own:

  <image>.cue  one per disc image, made from the cue that normalise would
               split by: UTF-8 whatever its encoding was, naming the image
               as it is called here (a cue often names the .wav it was
               ripped to). The source's own cues are not linked. A music
               server that reads cue sheets shows the image as tracks.
  cover.jpg    the folder's front, from its images by name and shape. None
               found: the album is listed as without a cover. One already in
               the play folder stays.

Discs of one set (folders CD1, CD2, or several images in one folder) get
disc numbers and one album title. Two folders with the same artist and title
(pressings of one album) would be one album in a music server, so there the
title carries the edition from the folder name.

Artists are as the cues credit them. A folder can be given one album artist
instead: it goes into its cues as the album's performer, so all its disc
images are under that name, and each track keeps the credit it had. Separate
tracks have their artist in tags of their own, which are never written.

Task kinds:
  play         {"source": a folder under the downloads folder or the music
               root, "album_artist": a name, "" for as credited, left out to
               keep what the folder has}; `plays` keeps the result. It can
               run again: links and covers there stay, new files come in,
               cues are made anew.
  play-marked  every 30 minutes: queues `play` for each folder holding a file
               named `.justplay` that was never put there (a removed one is
               not brought back by its marker).

Delete kind `play-remove`: takes a folder out again. Refused when an audio
file has no other link left: it would be the last copy.

A folder played this way has hard links, so the artist run leaves it out;
remove it from the play folder first to import it properly.
"""

import errno
import json
import os
import re
from collections import defaultdict

import mutagen

from . import covers, db, deletes, tasks
from .audio import wv_image
from .normalise.cue import choose_cue
from .normalise.plan import file_facts, find_images
from .pipeline import Locked, lock, lock_holder, work_dir
from .text import AUDIO_EXTS, DISC_DIR, SKIP_DIRS, ext_of, junk_name, read_tags

KIND = "play"
MARKED = "play-marked"
REMOVE = "play-remove"
MARKER = ".justplay"
SCHEDULE_MINUTES = 30
MARKER_DEPTH = 5  # folders below the downloads folder a marker is looked for
# the image formats a cue-reading Navidrome plays as tracks
CUE_FORMATS = {"flac", "ape", "wv", "wav", "mp3"}
FRAMES = 75  # of a cue sheet, per second

DISC_TAIL = re.compile(
    r"\s*[-,:]?\s*[\[(]?\s*\b(?:cd|disc|disk|диск)\s*[-_.#№]?\s*\d+(?:\s*(?:of|/|из)\s*\d+)?\s*[\])]?\s*$", re.I
)
FRONT_WORD = re.compile(r"(?<![a-z])(front|face|cover|folder|обложка)(?![a-z]{3})", re.I)
NOT_FRONT = re.compile(
    r"(?<![a-z])(back|rear|cd|disc|disk|inside|inlay|inner|insert|obi|tray|booklet|matrix|label|side|spine|list)", re.I
)


class Refused(Exception):  # noqa: N818
    """A folder that cannot be played this way; the message says why."""


def configured(settings) -> bool:
    return bool(settings.play_dir and settings.music_root)


# --- which folder ---------------------------------------------------------------------------


def _under(path: str, root) -> bool:
    return bool(root) and path.startswith(os.path.realpath(str(root)).rstrip(os.sep) + os.sep)


def place(settings, source: str) -> tuple[str, str]:
    """(the folder's real path, its name under the play folder): under the
    downloads folder, or an artist's folder (or below one) at the music root."""
    from .artists import skipped

    if not configured(settings):
        raise Refused("no play folder: set YAMLO_PLAY_DIR")
    root = os.path.realpath(str(settings.music_root))
    path = os.path.realpath(os.path.join(root, source))
    if not os.path.isdir(path):
        raise Refused(f"not a folder: {source}")
    if _under(path, settings.downloads_dir):
        return path, os.path.relpath(path, os.path.realpath(str(settings.downloads_dir)))
    if not _under(path, root):
        raise Refused(f"not under the downloads folder or the music root: {source}")
    rel = os.path.relpath(path, root)
    others = [os.path.realpath(str(d)) for d in (settings.downloads_dir, settings.intake_dir) if d]
    if skipped(rel.split(os.sep)[0], settings) or any(path == d or _under(path, d) for d in others):
        raise Refused(f"not an artist's folder: {source}")
    return path, rel


def _dirs(dns: list[str]) -> list[str]:
    return sorted(d for d in dns if d not in SKIP_DIRS and not d.startswith((".", "@")))


def _is_audio(name: str) -> bool:
    return ext_of(name) in AUDIO_EXTS and not name.startswith(".") and not junk_name(name)


# --- cue sheets -----------------------------------------------------------------------------


def _one_line(v) -> str:
    """A value for a quoted cue field: one line, no double quotes."""
    return " ".join(str(v or "").replace('"', "'").split())


def _tags(path: str) -> dict[str, str]:
    try:
        f = mutagen.File(path)
        return read_tags(f)[1] if f is not None else {}
    except Exception:  # noqa: BLE001 -- a file mutagen cannot read has no tags to give
        return {}


def _starts(path: str, entry: dict, duration: float | None) -> list[tuple[dict, int]]:
    """Each track with where it starts, in cue frames; [] when the cue does
    not fit the image."""
    rate = 0
    if any("idx_samples" in t for t in entry["tracks"]):
        rate = mutagen.File(path).info.sample_rate
    out = []
    for t in entry["tracks"]:
        idx = t.get("idx") or {k: v * FRAMES // rate for k, v in t["idx_samples"].items()}
        out.append((t, idx[1]))
    at = [s for _, s in out]
    if any(b <= a for a, b in zip(at, at[1:], strict=False)) or (duration and at[-1] >= duration * FRAMES):
        return []
    return out


def cue_text(image: str, album: dict, tracks: list[tuple[dict, int]]) -> str:
    lines = []
    for key in ("genre", "date"):
        if album.get(key):
            lines.append(f'REM {key.upper()} "{_one_line(album[key])}"')
    if album.get("disc"):
        lines += [f"REM DISCNUMBER {album['disc']}", f"REM TOTALDISCS {album['discs']}"]
    lines += [f'PERFORMER "{_one_line(album["performer"])}"', f'TITLE "{_one_line(album["title"])}"',
              f'FILE "{image}" WAVE']  # fmt: skip
    for n, (t, start) in enumerate(tracks, 1):
        m, s, f = start // (60 * FRAMES), start // FRAMES % 60, start % FRAMES
        lines += [f"  TRACK {n:02d} AUDIO", f'    TITLE "{_one_line(t.get("title")) or f"Track {n:02d}"}"',
                  f'    PERFORMER "{_one_line(t.get("performer")) or _one_line(album["performer"])}"',
                  f"    INDEX 01 {m:02d}:{s:02d}:{f:02d}"]  # fmt: skip
    return "\n".join(lines) + "\n"


def _set_title(titles: list[str]) -> str:
    """One title for the discs of a set: without "(CD 1)", or what the
    discs' titles start with ("Live (ABC 5169)" and "(ABC 5170)": "Live")."""
    cut = [DISC_TAIL.sub("", t).strip() or t for t in titles]
    if len({t.casefold() for t in cut}) == 1:
        return cut[0]
    head = whole = os.path.commonprefix(cut)
    for a, b in ("()", "[]"):
        if head.count(a) > head.count(b):
            head = head[: head.rindex(a)]
    in_bracket = head != whole  # they differ inside a bracket only: a number
    head = head.strip(" -,:([")
    return head if len(head) >= 4 and (in_bracket or 2 * len(head) >= min(map(len, cut))) else ""


def _edition(folder: str) -> str:
    """What tells a pressing from another: the bracket its folder name ends with, else the name."""
    name = os.path.basename(folder)
    m = re.search(r"[\[(]([^\[\]()]+)[\])]\s*$", name)
    return m.group(1).strip() if m else name


# --- covers ---------------------------------------------------------------------------------


def _says_front(stem: str) -> bool:
    if re.search(r"(?<![a-z])front(?![a-z])", stem) and not re.search(r"(?<![a-z])(back|inside|inner)", stem):
        return True  # "booklet (front)"
    return bool(FRONT_WORD.search(stem)) and not NOT_FRONT.search(stem)


def front(base: str, own: str, rips: tuple[str, ...] = ()) -> str:
    """The front among the album's own images: a square one named as the front,
    then a square one with "front", "face" or "cover" in its name or named as
    the rip itself (`rips`: the audio files' names without extension), then a
    front of another shape, then the only square image there is. "" when none."""
    rips = {r.lower() for r in rips}
    order = ("front", "cover", "folder", "f")
    hits, square = [], []
    for rel in covers.source_images(base, own):
        stem = os.path.splitext(os.path.basename(rel))[0].lower()
        info = covers.image_info(os.path.join(base, rel))
        shape = covers.ratio(info)
        if not shape or min(info["width"], info["height"]) < covers.BULK_MIN_PX:
            continue
        is_square = covers.SQUARE[0] <= shape <= covers.SQUARE[1]
        size = -info["width"] * info["height"]
        named = covers.FRONT_NAME.match(stem)
        if is_square:
            square.append(rel)
        if named:
            hits.append((0 if is_square else 2, order.index(named.group(1)), size, rel))
        elif stem in rips or _says_front(stem):
            hits.append((1 if is_square else 3, 0, size, rel))
    if hits:
        return min(hits)[-1]
    return square[0] if len(square) == 1 and not NOT_FRONT.search(os.path.basename(square[0])) else ""


# --- the plan of a folder ---------------------------------------------------------------------


def _unit(folder: str, source: str) -> str:
    """The album's folder: a disc folder's parent, else the folder itself."""
    return os.path.dirname(folder) if folder != source and DISC_DIR.match(os.path.basename(folder)) else folder


def look(source: str, stopping=lambda: False, album_artist: str = "") -> dict:
    """What a folder holds: {"folders": {folder: {"audio", "images": [...]}},
    "notes": [...]}. Reads only. `album_artist` replaces each image's own
    album performer; the tracks keep theirs."""
    folders, notes = {}, []
    for dp, dns, fns in os.walk(source):
        dns[:] = _dirs(dns)
        if stopping():
            raise tasks.Stopped("asked to stop")
        audio = {n for n in fns if _is_audio(n) and not os.path.islink(os.path.join(dp, n))}
        rel = os.path.relpath(dp, source)
        for n in sorted(n for n in audio if wv_image(os.path.join(dp, n))):
            audio.discard(n)
            notes.append(f"{os.path.normpath(os.path.join(rel, n))}: left out, a WavPack inside a disc image does "
                         "not play from a link; an import splits it")  # fmt: skip
        if not audio:
            continue
        facts = {n: file_facts(os.path.join(dp, n)) for n in audio}
        images = []
        for name, cues in sorted(find_images(dp, sorted(fns), audio, facts).items()):
            label = os.path.normpath(os.path.join(rel, name))
            if ext_of(name) not in CUE_FORMATS:
                notes.append(f"{label}: one long track, a {ext_of(name)} image does not play as tracks")
                continue
            c = choose_cue(cues)
            tracks = _starts(os.path.join(dp, name), c["entry"], facts[name].duration)
            if not tracks:
                notes.append(f"{label}: one long track, its cue does not fit it")
                continue
            tags = _tags(os.path.join(dp, name))
            head = c["parsed"]["album"]
            people = {_one_line(t.get("performer")) for t, _ in tracks} - {""}
            alone = people.pop() if len(people) == 1 else ""
            credited = _one_line(head.get("performer") or tags.get("albumartist") or tags.get("artist") or alone)
            if album_artist and credited:
                tracks = [({**t, "performer": _one_line(t.get("performer")) or credited}, at) for t, at in tracks]
            images.append({
                "name": name, "tracks": tracks,
                "title": _one_line(head.get("title") or tags.get("album") or os.path.basename(_unit(dp, source))),
                "performer": album_artist or credited or ("Various Artists" if people else "Unknown Artist"),
                "genre": head.get("genre") or tags.get("genre"), "date": head.get("date") or tags.get("date"),
            })  # fmt: skip
        notes += [f"{os.path.normpath(os.path.join(rel, n))}: {f.error}" for n, f in sorted(facts.items()) if f.error]
        folders[dp] = {"audio": sorted(audio), "images": images}
    apart = sum(len(f["audio"]) - len(f["images"]) for f in folders.values())
    if album_artist and apart:
        notes.append(f"separate tracks, which keep the artist in their own tags: {apart}")
    _number(folders, source)
    return {"folders": folders, "notes": notes}


def _number(folders: dict, source: str) -> None:
    """Disc numbers and one title inside a set; an edition in the title where
    two sets would be one album."""
    sets = defaultdict(list)  # album folder -> its images, in disc order
    for dp in sorted(folders, key=lambda d: [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", d)]):
        sets[_unit(dp, source)] += folders[dp]["images"]
    names = defaultdict(list)
    for unit, images in sets.items():
        if len(images) > 1:
            title = _set_title([i["title"] for i in images])
            for n, i in enumerate(images, 1):
                i.update(disc=n, discs=len(images))
                if title:
                    i.update(title=title, performer=images[0]["performer"])
        for key in {(i["performer"].casefold(), i["title"].casefold()) for i in images}:
            names[key].append(unit)
    for (performer, title), units in names.items():
        if len(units) < 2:
            continue
        labels = [_edition(u) for u in units]
        for unit, label in zip(units, labels, strict=True):
            label = label if labels.count(label) == 1 else os.path.relpath(unit, source)
            for i in sets[unit]:
                if (i["performer"].casefold(), i["title"].casefold()) == (performer, title):
                    i["title"] = f"{i['title']} [{label}]"


# --- putting it there ---------------------------------------------------------------------------


def _write(path: str, data: bytes) -> bool:
    """The file with these bytes, replaced as a whole; False when it has them."""
    try:
        with open(path, "rb") as fh:
            if fh.read() == data:
                return False
    except FileNotFoundError:
        pass
    tmp = f"{path}.yamlo-tmp"
    with open(tmp, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)
    return True


def _link(src: str, dst: str) -> bool:
    try:
        os.link(src, dst)
        return True
    except FileExistsError:
        if os.path.samefile(src, dst):
            return False
        raise tasks.Stopped(f"another file has that name already: {dst}") from None
    except OSError as e:
        if e.errno == errno.EXDEV:
            raise tasks.Stopped("the play folder is on another filesystem: a hard link cannot cross") from None
        raise


def put(source: str, dest: str, stopping=lambda: False, album_artist: str = "") -> dict:
    """The folder in the play folder; what was done. Nothing is written into
    the source, and no audio is written at all."""
    seen = look(source, stopping, album_artist)
    if not seen["folders"]:
        raise tasks.Stopped("no audio in that folder")
    c = {"folders": len(seen["folders"]), "files": 0, "linked": 0, "images": 0, "tracks": 0, "covers": 0}
    bare, notes = [], list(seen["notes"])
    for dp, f in seen["folders"].items():
        if stopping():
            raise tasks.Stopped("asked to stop; run it again to go on")
        rel = os.path.relpath(dp, source)
        to = os.path.normpath(os.path.join(dest, rel))
        os.makedirs(to, exist_ok=True)
        for n in f["audio"]:
            c["files"] += 1
            c["linked"] += _link(os.path.join(dp, n), os.path.join(to, n))
        for i in f["images"]:
            text = cue_text(i["name"], i, i["tracks"])
            _write(os.path.join(to, os.path.splitext(i["name"])[0] + ".cue"), text.encode())
            c["images"] += 1
            c["tracks"] += len(i["tracks"])
        c["tracks"] += len(f["audio"]) - len(f["images"])
        cover = os.path.join(to, "cover.jpg")
        if not os.path.exists(cover):
            unit = _unit(dp, source)
            own = os.path.relpath(dp, unit) if dp != unit else ""
            pick = front(unit, own, tuple(os.path.splitext(n)[0] for n in f["audio"]))
            if pick:
                try:
                    with open(os.path.join(unit, pick), "rb") as fh:
                        _write(cover, covers.prepare(fh.read()))
                except tasks.Stopped as e:
                    notes.append(f"{os.path.normpath(os.path.join(rel, pick))}: {e}")
        if os.path.exists(cover):
            c["covers"] += 1
        elif not covers.embedded_front(os.path.join(dp, f["audio"][0])):
            bare.append(rel)
    return {**c, "no_cover": bare, "notes": notes}


# --- the tasks ----------------------------------------------------------------------------------


def _holder(run: tasks.Run) -> str:
    return f"task:{run.id}"


def setup(run: tasks.Run, first: str) -> None:
    try:
        run.ctx["place"] = place(run.settings, run.args["source"])
        run.ctx["lock"] = lock(work_dir(run.settings), KIND, holder=_holder(run))
    except (Refused, Locked) as e:
        raise tasks.Stopped(str(e)) from None


def teardown(run: tasks.Run, outcome: str, step: str, note: str) -> None:
    lk = run.ctx.get("lock")
    if lk and outcome != "interrupted" and lock_holder(os.path.dirname(lk)).split("\t")[1:2] == [_holder(run)]:
        os.unlink(lk)


def step_put(run: tasks.Run) -> dict:
    from . import navidrome

    source, name = run.ctx["place"]
    artist = run.args.get("album_artist")
    if artist is None:
        row = run.conn.execute("SELECT album_artist FROM plays WHERE name = ?", (name,)).fetchone()
        artist = row["album_artist"] if row else ""
    res = put(source, os.path.join(str(run.settings.play_dir), name), run.stopping, artist)
    run.conn.execute(
        """INSERT INTO plays (name, source, state, summary, who, updated, album_artist)
           VALUES (?, ?, 'there', ?, ?, ?, ?)
           ON CONFLICT (name) DO UPDATE SET source = excluded.source, state = excluded.state,
               summary = excluded.summary, who = excluded.who, updated = excluded.updated,
               album_artist = excluded.album_artist""",
        (name, source, json.dumps(res, ensure_ascii=False), run.task["who"], db.now(), artist),
    )
    navidrome.request_scan(run.conn, run.settings, who=_holder(run))
    return {k: v for k, v in res.items() if isinstance(v, int)} | {"no_cover": len(res["no_cover"])}


def queue(conn, settings, source: str, who: str = "", album_artist: str | None = None) -> int:
    """The task that puts a folder there; the open one when the same waits
    already. `album_artist`: "" for as credited, None to keep what it has."""
    path, _ = place(settings, source)
    args = {"source": path}
    if album_artist is not None:
        args["album_artist"] = _one_line(album_artist)
    for t in conn.execute("SELECT id, args FROM tasks WHERE kind = ? AND state IN ('queued', 'running')", (KIND,)):
        if json.loads(t["args"] or "{}") == args:
            return int(t["id"])
    return tasks.enqueue(conn, KIND, args, who=who)


def marked(settings) -> list[str]:
    """The folders holding a `.justplay` file: anywhere in the downloads
    folder down to MARKER_DEPTH, and the artist folders at the music root."""
    from .artists import skipped

    out = []
    if settings.downloads_dir and os.path.isdir(settings.downloads_dir):
        top = os.path.realpath(str(settings.downloads_dir))
        for dp, dns, fns in os.walk(top):
            if MARKER in fns and dp != top:
                out.append(dp)
                dns[:] = []  # the whole folder is in: a marker below adds nothing
            elif dp.count(os.sep) - top.count(os.sep) >= MARKER_DEPTH:
                dns[:] = []
            else:
                dns[:] = _dirs(dns)
    root = os.path.realpath(str(settings.music_root))
    for name in sorted(os.listdir(root)):
        if not skipped(name, settings) and os.path.isfile(os.path.join(root, name, MARKER)):
            out.append(os.path.join(root, name))
    return out


def step_marked(run: tasks.Run) -> dict:
    queued = []
    for path in marked(run.settings):
        try:
            _, name = place(run.settings, path)
        except Refused:
            continue
        if run.conn.execute("SELECT 1 FROM plays WHERE name = ?", (name,)).fetchone() is None:
            queued.append(queue(run.conn, run.settings, path, who=run.task["who"]))
    return {"queued": queued}


tasks.kind(KIND, [("put", step_put)], setup=setup, teardown=teardown)
tasks.kind(MARKED, [("look", step_marked)])


# --- taking it out ------------------------------------------------------------------------------


def _last_copies(files: list[dict]) -> list[str]:
    return [f["path"] for f in files if _is_audio(os.path.basename(f["path"])) and os.stat(f["path"]).st_nlink < 2]


def plan_remove(conn, settings, target: str) -> dict:
    if not configured(settings):
        raise tasks.Stopped("no play folder: set YAMLO_PLAY_DIR")
    top = os.path.realpath(str(settings.play_dir))
    folder = os.path.realpath(os.path.join(top, target))
    if not _under(folder, top) or not os.path.isdir(folder):
        raise tasks.Stopped(f"not in the play folder: {target}")
    files, dirs = [], []
    for dp, _, fns in os.walk(folder):
        dirs.append(dp)
        files += [{"path": os.path.join(dp, n), "size": os.lstat(os.path.join(dp, n)).st_size} for n in sorted(fns)]
    last = _last_copies(files)
    if last:
        raise tasks.Stopped(f"{len(last)} audio files have no other copy (the source is gone), so nothing is"
                            f" planned: {'; '.join(last[:5])}")  # fmt: skip
    up = os.path.dirname(folder)
    while _under(up, top):
        dirs.append(up)  # goes only when empty
        up = os.path.dirname(up)
    audio = sum(_is_audio(os.path.basename(f["path"])) for f in files)
    return {"files": files, "dirs": dirs, "summary": f"{target}: out of the play folder; {audio} audio files stay where"
            " they were linked from", "checks": ["every audio file has another link: no music is deleted"]}  # fmt: skip


def run_remove(conn, settings, row, plan: dict) -> dict:
    there = [f for f in plan["files"] if os.path.exists(f["path"])]
    last = _last_copies(there)
    if last:
        raise tasks.Stopped(f"{len(last)} audio files have no other copy any more, nothing deleted: {last[0]}")
    return deletes.remove_listed(plan)


def after_remove(conn, settings, row, plan: dict, result: dict) -> None:
    from . import navidrome

    name = os.path.normpath(row["target"])
    for r in conn.execute("SELECT name FROM plays").fetchall():
        if r["name"] == name or r["name"].startswith(name + os.sep):
            conn.execute("UPDATE plays SET state = 'removed', updated = ? WHERE name = ?", (db.now(), r["name"]))
    navidrome.request_scan(conn, settings, who="play-remove")


deletes.kind(REMOVE, plan_remove, run=run_remove, after=after_remove)
