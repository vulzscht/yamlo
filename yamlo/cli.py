"""yamlo web | worker | migrate | task <kind> | fixtures <dir>"""

import argparse
import json
import logging
import sys

from . import db, tasks
from .settings import load


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="yamlo", description="yet another music library organizer")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("web", help="the web UI and API")
    sub.add_parser("worker", help="runs queued tasks")
    sub.add_parser("migrate", help="creates or upgrades the database, then exits")
    f = sub.add_parser("fixtures", help="writes a small test collection of sine tones")
    f.add_argument("dir")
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
