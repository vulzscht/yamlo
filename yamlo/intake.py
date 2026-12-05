"""The Lidarr intake: a scheduled task (kind `intake`, schedule `intake`,
every 6 hours; off until YAMLO_INTAKE_DIR and YAMLO_DOWNLOADS_DIR are set).

Lidarr renames what it imports into its media folder, and those files are
hard links to what the torrent client seeds from the downloads folder. A
tag write into them would change the torrent's data, so the intake runs in
two halves:

  import  `beet -c intake.yaml import -q -l <log> --set intake=lidarr
          <media folder>`: each album Lidarr finished is hard-linked into
          the library under beets' path format, the match in beets'
          database only (the intake overlay: write nothing, no embedded art,
          no replaygain, take as-is what does not match, no doubles check).
          beets' incremental history keeps an album from coming in twice.
          The move log and the import log go to <work dir>/_intake/beets/.
  write   for each `intake:lidarr` item without `intake_written`: while a
          file under the downloads folder shares its inode it is still
          seeded and is left alone; once none does, beets' `try_write`
          writes its tags and the item gets `intake_written=1`. This is rule
          1's one exception (write.py): the file's link to Lidarr's media
          folder remains, so the guarded write's link-count rule would never
          let it through; the downloads folder's inodes are the check.

The link count of the library file alone would mislead (it keeps the link
to the media folder, and the media folder may link to other folders), so the
write looks for the inode under the downloads folder itself.

The task holds the work dir's lock. After either half changed something, a
Navidrome scan is queued (a full one after tag writes). The intake folder,
the library and the downloads folder must be on one filesystem: a hard link
does not cross mounts.
"""

import csv
import os
import time

from . import tasks
from .pipeline import Locked, Stop, lock, lock_holder, make_beets, work_dir

KIND = "intake"
STATE = "_intake"  # its folder in the work dir
SCHEDULE_MINUTES = 360
SKIP_DIRS = ("@eaDir", "#recycle")


def configured(settings) -> bool:
    return bool(settings.intake_dir and settings.downloads_dir)


def state_dir(settings) -> str:
    return os.path.join(work_dir(settings), STATE, "beets")


def _rows(path: str) -> int:
    try:
        with open(path, encoding="utf-8", newline="") as fh:
            return sum(1 for _ in csv.reader(fh, delimiter="\t"))
    except FileNotFoundError:
        return 0


def downloads_inodes(root: str) -> set[tuple[int, int]]:
    """(device, inode) of every file under the downloads folder that has
    another link."""
    ino = set()
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d not in SKIP_DIRS]
        for n in fns:
            try:
                st = os.lstat(os.path.join(dp, n))
            except OSError:
                continue
            if st.st_nlink > 1:
                ino.add((st.st_dev, st.st_ino))
    return ino


def open_library(beets):
    """beets' library, with yamlo's beets config loaded (in this process:
    the write half uses beets' own `try_write`)."""
    from beets import config
    from beets.library import Library

    config.clear()
    config.read(user=False, defaults=True)
    config.set_file(os.path.join(beets.config_dir, "config.yaml"))
    return Library(beets.library_db, beets.library_dir)


def write_deferred(lib, downloads: str, dry_run: bool = False, stopping=lambda: False) -> dict:
    """The write half (see the module's docstring). Each item written is
    stored at once, so an interrupted run goes on where it was."""
    seeded = downloads_inodes(downloads)
    todo = [i for i in lib.items("intake:lidarr") if not i.get("intake_written")]
    written = waiting = failed = 0
    problems: list[str] = []
    folders: set[str] = set()
    for n, item in enumerate(todo):
        if n and n % 50 == 0 and stopping():
            raise tasks.Interrupted()
        path = os.fsdecode(item.path)
        try:
            st = os.stat(path)
        except OSError as e:
            failed += 1
            problems.append(f"missing ({type(e).__name__}): {path}")
            continue
        if (st.st_dev, st.st_ino) in seeded:
            waiting += 1
            continue
        if dry_run:
            written += 1
            continue
        if item.try_write():
            item["intake_written"] = 1
            item.store()
            written += 1
            folders.add(os.path.dirname(path))
        else:
            failed += 1
            problems.append(f"write failed: {path}")
    # a music server's scanner looks at a folder's mtime too
    for d in folders:
        try:
            os.utime(d, None)
        except OSError:
            pass
    return {"seeded": len(seeded), "todo": len(todo), "written": written, "waiting": waiting, "failed": failed,
            "problems": problems[:20], "dry_run": dry_run}  # fmt: skip


# --- the task ------------------------------------------------------------------------------


def _holder(run: tasks.Run) -> str:
    return f"task:{run.id}"


def setup(run: tasks.Run, first: str) -> None:
    s = run.settings
    if not configured(s):
        raise tasks.Stopped("settings missing for the intake: YAMLO_INTAKE_DIR, YAMLO_DOWNLOADS_DIR")
    try:
        run.ctx["lock"] = lock(work_dir(s), KIND, holder=_holder(run))
    except Locked as e:
        raise tasks.Stopped(str(e)) from None
    try:
        run.ctx["beets"] = make_beets(s, str(s.music_root or ""), run.args.get("plugins"))
    except Stop as e:
        raise tasks.Stopped(str(e)) from None


def step_import(run: tasks.Run) -> dict:
    from . import navidrome

    s, beets = run.settings, run.ctx["beets"]
    bdir = state_dir(s)
    os.makedirs(bdir, exist_ok=True)
    logs = {"movelog": os.path.join(bdir, "moves.tsv"), "ambiguous": os.path.join(bdir, "ambiguous.tsv"),
            "doubles": os.path.join(bdir, "doubles-refused.tsv")}  # fmt: skip
    before = _rows(logs["movelog"])
    log_file = os.path.join(bdir, f"intake-{time.strftime('%Y%m%d-%H%M%S')}.log")
    r = beets.import_folders([str(s.intake_dir)], overlay="intake", logs=logs, sets={"intake": "lidarr"},
                             log_file=log_file)  # fmt: skip
    linked = _rows(logs["movelog"]) - before
    if linked:
        navidrome.request_scan(run.conn, s, who=_holder(run))
    if r.returncode != 0:
        raise tasks.Stopped(f"beet import exited {r.returncode}; its log: {os.path.basename(log_file)}")
    return {"linked": linked, "log": os.path.basename(log_file)}


def step_write(run: tasks.Run) -> dict:
    from . import navidrome

    res = write_deferred(open_library(run.ctx["beets"]), str(run.settings.downloads_dir),
                         dry_run=bool(run.args.get("dry_run")), stopping=run.stopping)  # fmt: skip
    if res["written"] and not res["dry_run"]:
        navidrome.request_scan(run.conn, run.settings, full=True, who=_holder(run))
    return res


def teardown(run: tasks.Run, outcome: str, step: str, note: str) -> None:
    if outcome == "interrupted":
        return  # still running: the next worker takes it over, lock and all
    lk = run.ctx.get("lock")
    if lk and lock_holder(os.path.dirname(lk)).split("\t")[1:2] == [_holder(run)]:
        os.unlink(lk)


tasks.kind(KIND, [("import", step_import), ("write", step_write)], setup=setup, teardown=teardown)
