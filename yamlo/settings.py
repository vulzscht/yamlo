"""Settings, from the environment only. Nothing about a particular site is
built in: paths, addresses and limits come from the deployment."""

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    # where yamlo keeps its own database (app.db); must be on a local or
    # block volume, never NFS (SQLite locking)
    data_dir: Path
    # beets' library database, opened read-only
    beets_library: Path | None
    # the root of the music collection (not used before phase 1)
    music_root: Path | None
    host: str
    port: int
    # a worker whose heartbeat is older than this is taken for dead and its
    # running task is resumed by the next worker
    worker_stale_seconds: int
    # how often an idle worker looks for work
    worker_poll_seconds: float

    @property
    def app_db(self) -> Path:
        return self.data_dir / "app.db"


def _path(name: str) -> Path | None:
    v = os.environ.get(name, "").strip()
    return Path(v) if v else None


def load() -> Settings:
    return Settings(
        data_dir=_path("YAMLO_DATA_DIR") or Path("./data"),
        beets_library=_path("YAMLO_BEETS_LIBRARY"),
        music_root=_path("YAMLO_MUSIC_ROOT"),
        host=os.environ.get("YAMLO_HOST", "0.0.0.0"),
        port=int(os.environ.get("YAMLO_PORT", "8080")),
        worker_stale_seconds=int(os.environ.get("YAMLO_WORKER_STALE_SECONDS", "120")),
        worker_poll_seconds=float(os.environ.get("YAMLO_WORKER_POLL_SECONDS", "5")),
    )
