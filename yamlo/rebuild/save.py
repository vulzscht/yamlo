"""Keep the records the library can be made again from (YAMLO_REBUILD_DIR).

Task kind `rebuild-save`: looks at every album folder beets has. A folder
whose files are as its record has them is left; any other is read and its
record written anew: each file's name, size and date, the key of its audio
(parts.py), and the bytes around the audio. Covers go to blobs/, each kept
once; scans and other big files are kept by name and size only, they come
with the sources. A track cut from a disc image also has the image and where
it was cut, by the split logs.

The first run reads every MP3 and ALAC of the library whole. It works for
RUN_MINUTES at a time and queues itself again, so other tasks get their turn.

After a disk failure the library is empty or half gone. That must not reach
the records: a folder that beets still has but the disk has not keeps its
record, and when much of the library left beets at once the run stops. The
record of an album that left moves to gone/.

It runs every day, and after each task that changes the library.
"""

import csv
import glob
import gzip
import hashlib
import io
import json
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
import zipfile
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import mutagen as _mutagen

from .. import db, library, tasks
from ..text import AUDIO_EXTS, SKIP_DIRS, ext_of
from ..wholes import store as wholes
from . import parts

log = logging.getLogger("yamlo.rebuild")

KIND = "rebuild-save"
SCHEDULE_MINUTES = 24 * 60
RUN_MINUTES = 10
MIN_FREE = 200 << 20  # of the records' volume
SMALL = 64 << 10  # logs, cue sheets: kept whole
COVER = re.compile(r"^(cover|folder|front|artist)\.\w+$", re.I)
COVER_MAX = 40 << 20
GONE_FEW, GONE_SHARE = 50, 0.1
# the tasks after which the library may be another
CHANGES = {"artist", "import-picks", "reimport", "undo", "rematch", "cover-apply", "delete-run", "intake",
           "split-pair", "set-albumartist", "whole-rematch", "whole-undo"}  # fmt: skip
SCRIPT = "rebuild.pyz"
SCRIPT_MODULES = ("__init__.py", "audio.py", "text.py", "normalise/__init__.py", "normalise/pcm.py",
                  "rebuild/__init__.py", "rebuild/parts.py", "rebuild/run.py")  # fmt: skip


def configured(settings) -> bool:
    return bool(settings.rebuild_dir and settings.library_dir and settings.beets_library)


def record_id(folder: str) -> str:
    return hashlib.sha256(folder.encode("utf-8", "surrogateescape")).hexdigest()[:20]


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{threading.get_ident()}.new")  # two albums can have one cover
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def keep_blob(root: Path, data: bytes) -> str:
    sha = hashlib.sha256(data).hexdigest()
    path = root / "blobs" / sha[:2] / sha
    if not path.exists() or path.stat().st_size != len(data):
        _write(path, data)
    return sha


# --- where the tracks came from ---------------------------------------------------------


KEYS = {"flac-md5": "pcm:", "pcm-md5": "pcm:", "mpeg-frames": "mpeg:", "mdat": "mdat:"}


def _rows(path: str):
    try:
        with open(path, encoding="utf-8", errors="surrogateescape", newline="") as fh:
            yield from csv.reader(fh, delimiter="\t")
    except (OSError, csv.Error):
        return


def origins(settings) -> tuple[dict[str, str], dict[str, dict]]:
    """By the key of its audio: {key: the file it came from}, and
    {key: {"image", "key", "nth", "keys"}} for a track cut from an image
    (`keys`: those of all tracks of that image, in order)."""
    csv.field_size_limit(1 << 30)
    work = glob.escape(str(settings.work_dir)) if settings.work_dir else ""
    homes = [os.path.dirname(os.path.dirname(p)) for p in glob.glob(os.path.join(work, "*", "beets", "manifest.tsv"))]
    for pattern in settings.move_logs:  # an earlier tool's: <home>/beets/moves.tsv
        homes += [os.path.dirname(os.path.dirname(p)) for p in glob.glob(pattern)]
    came, cut = {}, {}
    for home in dict.fromkeys(homes):
        by_path = {}
        for p in sorted(glob.glob(os.path.join(glob.escape(home), "beets", "manifest*.tsv"))):
            for r in _rows(p):
                if len(r) >= 4 and r[2] in KEYS and r[3]:
                    by_path[r[0]] = KEYS[r[2]] + r[3]
        for p, k in by_path.items():
            came.setdefault(k, p)
        for r in _rows(os.path.join(home, "normalise", "done.tsv")):
            if len(r) < 9 or r[4] != "ok" or r[1] not in ("split", "redundant", "convert"):
                continue
            keys = [by_path.get(p, "") for p in json.loads(r[6]) if ext_of(p) in AUDIO_EXTS]
            src = os.path.join(r[2], r[3])
            md5 = re.search(r"\bMD5 ([0-9a-f]{32})\b", r[8])
            for n, k in enumerate(keys):
                if k and r[1] == "convert":
                    came[k] = src
                elif k:
                    cut[k] = {"image": src, "key": f"pcm:{md5[1]}" if md5 else "", "nth": n, "keys": keys}
    return came, cut


# --- one folder ---------------------------------------------------------------------------


def listing(folder: str) -> dict[str, os.stat_result]:
    out = {}
    for dp, dns, fns in os.walk(folder):
        dns[:] = sorted(d for d in dns if d not in SKIP_DIRS)
        for n in sorted(fns):
            p = os.path.join(dp, n)
            if not os.path.islink(p):
                out[p] = os.stat(p)
    return out


def _is_audio(path: str) -> bool:
    return ext_of(path) in AUDIO_EXTS


def read_audio(path: str, st: os.stat_result, known: str, keep) -> dict:
    """An audio file's part of the record. `known`: its key, when its audio
    was read before and only its tags are new."""
    start, end = parts.span(path)
    with open(path, "rb") as fh:
        head = fh.read(start)
        fh.seek(end)
        tail = fh.read()
    pics = parts.pictures(path)
    out = {"size": st.st_size, "mtime": st.st_mtime_ns, "audio": end - start,
           "head": parts.pack(head, pics, keep), "tail": parts.pack(tail, pics, keep)}  # fmt: skip
    if ext_of(path) == "flac":
        info = parts.flac_info(path)
        out |= {"samples": info["samples"], "seconds": round(info["samples"] / max(1, info["rate"]), 3)}
    else:
        try:
            out["seconds"] = round(_mutagen.File(path).info.length, 3)
        except Exception:  # noqa: BLE001 -- only used to find another rip
            pass
    out["key"] = known or parts.key(path)
    return out


def read_folder(folder: str, files: dict[str, os.stat_result], known: dict[str, str], keep) -> list[dict]:
    out = []
    for p, st in files.items():
        rel = os.path.relpath(p, folder)
        if _is_audio(p) and st.st_size:
            out.append({"name": rel, **read_audio(p, st, known.get(p, ""), keep)})
            continue
        f = {"name": rel, "size": st.st_size, "mtime": st.st_mtime_ns}
        if st.st_size <= SMALL or (COVER.match(os.path.basename(p)) and st.st_size <= COVER_MAX):
            f["blob"] = keep(Path(p).read_bytes())
        out.append(f)
    return out


def add_origins(files: list[dict], came: dict, cut: dict, samples) -> None:
    """Where each track came from. `samples(key)`: a track's length (in
    samples; of an MP3 the bytes of its frames), 0 when it is not known."""
    for f in files:
        k = f.get("key")
        if not k:
            continue
        c = cut.get(k)
        if c is None:
            if k in came:
                f["from"] = came[k]
            continue
        lengths = [samples(x) if x else 0 for x in c["keys"][: c["nth"]]]
        f["from"] = c["image"]
        f["cut"] = {"image": c["key"], "nth": c["nth"], "of": len(c["keys"]),
                    "start": sum(lengths) if all(lengths) else None}  # fmt: skip


# --- the script ---------------------------------------------------------------------------


def script() -> bytes:
    """rebuild.pyz: the script with the few modules it needs, mutagen among
    them. The same bytes for the same code."""
    here, tagger = Path(__file__).resolve().parent.parent, Path(_mutagen.__file__).resolve().parent
    names = [(f"yamlo/{n}", here / n) for n in SCRIPT_MODULES]
    names += [(f"mutagen/{p.relative_to(tagger).as_posix()}", p) for p in sorted(tagger.rglob("*.py"))]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in [("__main__.py", b"from yamlo.rebuild.run import main\n\nmain()\n"),
                           *((n, p.read_bytes()) for n, p in names)]:  # fmt: skip
            z.writestr(zipfile.ZipInfo(name), data, zipfile.ZIP_DEFLATED)
    return b"#!/usr/bin/env python3\n" + buf.getvalue()


# --- the task -------------------------------------------------------------------------------


def album_folders(settings, conn=None) -> set[str]:
    base = os.path.normpath(str(settings.library_dir))
    b = sqlite3.connect(f"{Path(settings.beets_library).resolve().as_uri()}?mode=ro", uri=True, timeout=30)
    try:
        found = {os.path.dirname(library.path_of(r[0], base)) for r in b.execute("SELECT path FROM items")}
    finally:
        b.close()
    found |= {a["folder"] for a in wholes.all_there(conn)} if conn is not None else set()
    inside = {d for d in found if d.startswith(base + os.sep)}
    return {d for d in inside if os.path.dirname(d) not in inside}  # a disc folder is its album's


def _drop(conn, root: Path, base: str, folders: list[str]) -> None:
    for folder in folders:
        name = record_id(os.path.relpath(folder, base)) + ".json.gz"
        if (root / "albums" / name).exists():
            (root / "gone").mkdir(exist_ok=True)
            os.replace(root / "albums" / name, root / "gone" / name)
        conn.execute("DELETE FROM rebuild_files WHERE folder = ?", (folder,))


def step_save(run: tasks.Run) -> dict:
    s, conn = run.settings, run.conn
    if not configured(s):
        raise tasks.Stopped("no folder for the records: set YAMLO_REBUILD_DIR")
    began, root, base = time.monotonic(), Path(s.rebuild_dir), os.path.normpath(str(s.library_dir))
    root.mkdir(parents=True, exist_ok=True)
    if not (root / SCRIPT).exists() or (root / SCRIPT).read_bytes() != script():
        _write(root / SCRIPT, script())
    have: dict[str, dict] = defaultdict(dict)
    for r in conn.execute("SELECT path, folder, size, mtime, ino, audio, key FROM rebuild_files"):
        have[r["folder"]][r["path"]] = r
    folders = album_folders(s, conn)
    left = [d for d in have if d not in folders]
    if len(left) > max(GONE_FEW, GONE_SHARE * len(have)):
        raise tasks.Stopped(f"{len(left)} of {len(have)} album folders left beets' library at once: the records stay"
                            " as they are")  # fmt: skip
    with ThreadPoolExecutor(8) as ex:
        now = dict(zip(sorted(folders), ex.map(listing, sorted(folders)), strict=True))
    missing = [d for d, files in now.items() if not any(map(_is_audio, files))]
    todo = [d for d, files in now.items() if d not in missing and {
        p: (st.st_size, st.st_mtime_ns) for p, st in files.items()
    } != {p: (r["size"], r["mtime"]) for p, r in have[d].items()}]  # fmt: skip
    res = {"albums": len(folders), "written": 0, "gone": 0, "missing": len(missing), "left": 0}
    if todo:
        # the audio of a file whose tags alone changed, or that only moved
        by_ino = {(r["ino"], r["audio"]): r["key"] for files in have.values() for r in files.values() if r["key"]}
        came, cut = origins(s)

    def known(files) -> dict[str, str]:
        out = {}
        for p, st in files.items():
            if _is_audio(p) and st.st_size and any(ino == st.st_ino for ino, _ in inos.get(st.st_ino, ())):
                a, b = parts.span(p)
                out[p] = by_ino.get((st.st_ino, b - a), "")
        return out

    inos = defaultdict(list)
    for k in by_ino if todo else ():
        inos[k[0]].append(k)

    def samples(k: str) -> int:
        r = conn.execute("SELECT samples, audio FROM rebuild_files WHERE key = ? LIMIT 1", (k,)).fetchone()
        return 0 if r is None else int(r["audio"] if k.startswith("mpeg:") else r["samples"])

    def one(folder: str):
        try:
            return folder, read_folder(folder, now[folder], known(now[folder]), lambda b: keep_blob(root, b)), ""
        except (OSError, ValueError, RuntimeError) as e:
            return folder, None, f"{type(e).__name__}: {e}"

    with ThreadPoolExecutor(max(1, s.workers)) as ex:
        while todo and not run.stopping() and time.monotonic() - began < RUN_MINUTES * 60:
            if shutil.disk_usage(root).free < MIN_FREE:
                raise tasks.Stopped(f"less than {MIN_FREE >> 20} MB free for the records in {root}")
            batch, todo = todo[: 4 * max(1, s.workers)], todo[4 * max(1, s.workers) :]
            for folder, files, why in ex.map(one, batch):
                if files is None:
                    log.warning("no record of an album folder: %s", why.split(":")[0])
                    res["unread"] = res.get("unread", 0) + 1
                    continue
                own = {
                    f["key"]: f["audio"] if f["key"].startswith("mpeg:") else f.get("samples", 0)
                    for f in files
                    if f.get("key")
                }
                add_origins(files, came, cut, lambda k, own=own: own.get(k) or samples(k))
                rel = os.path.relpath(folder, base)
                rec = {"version": 1, "folder": rel, "saved": db.now(), "files": files}
                data = json.dumps(rec, ensure_ascii=False).encode("utf-8", "surrogateescape")
                _write(root / "albums" / f"{record_id(rel)}.json.gz", gzip.compress(data, 6, mtime=0))
                conn.execute("BEGIN")
                conn.execute("DELETE FROM rebuild_files WHERE folder = ?", (folder,))
                conn.executemany(
                    "INSERT OR REPLACE INTO rebuild_files (path, folder, size, mtime, ino, audio, key, samples)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [(p, folder, st.st_size, st.st_mtime_ns, st.st_ino, f.get("audio", 0), f.get("key", ""),
                      f.get("samples", 0)) for (p, st), f in zip(now[folder].items(), files, strict=True)],
                )  # fmt: skip
                conn.execute("COMMIT")
                res["written"] += 1
    if run.stopping():
        raise tasks.Interrupted
    if not todo:
        _drop(conn, root, base, left)
        res["gone"] = len(left)
    else:
        res["left"] = len(todo)
        res["task"] = tasks.enqueue(conn, KIND, {}, who=run.task["who"])
    return res


def queue_after(conn, settings, kind: str, who: str = "") -> int | None:
    """The task after one that changes the library; None when it is queued."""
    if kind not in CHANGES or not configured(settings):
        return None
    if conn.execute("SELECT 1 FROM tasks WHERE kind = ? AND state = 'queued'", (KIND,)).fetchone():
        return None
    return tasks.enqueue(conn, KIND, {}, who=who)


tasks.kind(KIND, [("save", step_save)])
