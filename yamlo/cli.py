"""yamlo web | worker | migrate | task <kind> | fixtures <dir> | artist <folder>"""

import argparse
import json
import logging
import sys

from . import (
    artist_task,  # noqa: F401  (registers the artist kind)
    db,
    tasks,
)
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
