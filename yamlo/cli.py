"""yamlo web | worker | migrate | task <kind> | fixtures <dir> | artist <folder> |
import-tracker <dir> | import-review <dir> | import-covers <fixed.tsv> | import-doubles <dir> |
known-artists <file>"""

import argparse
import contextlib
import json
import logging
import sys

from . import (
    artist_task,  # noqa: F401  (registers the artist kind)
    artists,  # noqa: F401  (registers the scan kind)
    bring_folders,
    covers,  # noqa: F401  (registers the covers-scan and cover-apply kinds)
    db,
    deletes,  # noqa: F401  (registers the delete kinds)
    doubles,  # noqa: F401  (registers doubles-plan and the doubles delete kinds)
    intake,  # noqa: F401  (registers the intake kind)
    navidrome,  # noqa: F401  (registers the navidrome-scan kind)
    picks,  # noqa: F401  (registers the import-picks kind)
    play,  # noqa: F401  (registers the play and play-marked kinds, play-remove)
    rematch,  # noqa: F401  (registers the rematch kind)
    split_pair,  # noqa: F401  (registers the split-pair kind)
    splits,  # noqa: F401  (registers the split-albums and set-albumartist kinds)
    suspects,  # noqa: F401  (registers the library-check kind)
    tasks,
)
from .identify import task as _identify_task  # noqa: F401  (registers the identify kind)
from .settings import load


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="yamlo", description="yet another music library organizer")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("web", help="the web UI and API")
    sub.add_parser("worker", help="runs queued tasks")
    sub.add_parser("migrate", help="creates or upgrades the database, then exits")
    f = sub.add_parser("fixtures", help="writes a small test collection of sine tones")
    f.add_argument("dir")
    a = sub.add_parser("artist", help="one artist folder through every step (decode ... tidy)")
    a.add_argument("folder", help="the artist folder, absolute or under the music root")
    a.add_argument("--plan", action="store_true", help="write nothing under the music root; say what would be done")
    a.add_argument("--from", dest="start", default="decode", help="the step to start at")
    a.add_argument("--accept-decode", action="store_true", help="go on past files that fail to decode, listed")
    a.add_argument("--out", help="the output folder (default: <work dir>/<artist folder>)")
    a.add_argument("--set", action="append", default=[], metavar="FIELD=VALUE", help="set on every imported item")
    a.add_argument("--as-is", action="store_true", help="take what does not match as it is")
    a.add_argument("--steal-lock", action="store_true", help="take over the lock of a run that is gone")
    i = sub.add_parser("import-tracker", help="an earlier tool's artist queue (tracker.tsv) into the database")
    i.add_argument("work_dir", help="the folder with tracker.tsv and a state folder per artist")
    i.add_argument("--apply", action="store_true", help="write; without it, only the counts")
    r = sub.add_parser("import-review", help="an earlier tool's review state (review.json, picks) into the database")
    r.add_argument("work_dir", help="the folder with review.json, picks-done.tsv and picks.tsv")
    r.add_argument("--page-picks", help="a folder of the review page's pick documents (JSON)")
    r.add_argument("--apply", action="store_true", help="write; without it, only the counts")
    c = sub.add_parser("import-covers", help="an earlier tool's cover log (fixed.tsv) as decisions in the database")
    c.add_argument("tsv", help="fixed.tsv: at, album_id, album, old_cover, kept_as, new_cover, result")
    c.add_argument("--apply", action="store_true", help="write; without it, only the counts")
    d = sub.add_parser("import-doubles", help="an earlier tool's doubles state (quarantined.tsv, resolve.tsv)")
    d.add_argument("work_dir", help="the folder with doubles/quarantined.tsv, resolve.tsv and doubles.tsv")
    d.add_argument("--apply", action="store_true", help="write; without it, only the counts")
    k = sub.add_parser("known-artists", help="the artists the Downloads page sorts the folders by, one name a line")
    k.add_argument("file", help="replaces the list there is; - reads the standard input")
    t = sub.add_parser("task", help="queues a task")
    t.add_argument("kind", choices=sorted(tasks.KINDS))
    t.add_argument("--args", default="{}", help="JSON arguments")
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = load()

    if args.cmd == "fixtures":
        from pathlib import Path

        from .fixtures import make

        print(make(Path(args.dir)))
        return 0
    if args.cmd == "artist":
        from .pipeline import Options, run_artist

        sets = dict(kv.split("=", 1) for kv in args.set)
        opts = Options(plan=args.plan, start=args.start, accept_decode=args.accept_decode, as_is=args.as_is,
                       sets=sets, steal_lock=args.steal_lock)  # fmt: skip
        status = run_artist(settings, args.folder, opts, args.out, say=lambda m: print(m, flush=True))
        return 0 if status == "ok" or args.plan else 2
    if args.cmd == "migrate":
        version = db.migrate(db.connect(settings.app_db))
        print(f"schema version {version}")
        return 0
    if args.cmd == "import-tracker":
        conn = db.open_db(settings.app_db)
        counts = artists.import_tracker(conn, args.work_dir, apply=args.apply, who="cli")
        for k, v in counts.items():
            print(f"{k}\t{v}")
        print("written" if args.apply else "dry run: nothing written (--apply writes)")
        return 0
    if args.cmd == "import-review":
        from . import review

        conn = db.open_db(settings.app_db)
        counts = review.import_review(conn, args.work_dir, args.page_picks, apply=args.apply, who="cli")
        for k, v in counts.items():
            print(f"{k}\t{v}")
        print("written" if args.apply else "dry run: nothing written (--apply writes)")
        return 0
    if args.cmd == "import-covers":
        conn = db.open_db(settings.app_db)
        counts = covers.import_fixed(conn, args.tsv, apply=args.apply, who="cli")
        for k, v in counts.items():
            print(f"{k}\t{v}")
        print("written" if args.apply else "dry run: nothing written (--apply writes)")
        return 0
    if args.cmd == "import-doubles":
        conn = db.open_db(settings.app_db)
        counts = doubles.import_doubles(conn, settings, args.work_dir, apply=args.apply, who="cli")
        for k, v in counts.items():
            print(f"{k}\t{v}")
        print("written" if args.apply else "dry run: nothing written (--apply writes)")
        return 0
    if args.cmd == "known-artists":
        with contextlib.nullcontext(sys.stdin) if args.file == "-" else open(args.file, encoding="utf-8") as fh:
            names = sorted({line.strip() for line in fh} - {""})
        if not names:
            print("no names in it: the list stays as it was", file=sys.stderr)
            return 1
        conn = db.open_db(settings.app_db)
        tasks.set_setting(conn, bring_folders.KNOWN, json.dumps(names, ensure_ascii=False), "cli")
        print(f"{len(names)} known artists")
        return 0
    if args.cmd == "task":
        conn = db.open_db(settings.app_db)
        print(tasks.enqueue(conn, args.kind, json.loads(args.args)))
        return 0
    if args.cmd == "worker":
        from .worker import Worker

        Worker(settings).run_forever()
        return 0
    if args.cmd == "web":
        import uvicorn

        from .web import create_app

        uvicorn.run(create_app(settings), host=settings.host, port=settings.port, log_level="info")
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
