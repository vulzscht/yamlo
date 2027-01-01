"""Settings, from the environment only. Nothing about a particular site is
built in: paths, addresses and limits come from the deployment."""

import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from . import __version__

TB = 10**12


@dataclass(frozen=True)
class Settings:
    # where yamlo keeps its own database (app.db); must be on a local or
    # block volume, never NFS (SQLite locking)
    data_dir: Path
    # beets' library database, opened read-only by the web side
    beets_library: Path | None
    # the root of the music collection: one mount, so a move is a rename
    music_root: Path | None
    host: str
    port: int
    # a worker whose heartbeat is older than this is taken for dead and its
    # running task is resumed by the next worker
    worker_stale_seconds: int
    # how often an idle worker looks for work
    worker_poll_seconds: float
    # where the library work keeps its per-artist state (plans, manifests,
    # move logs); defaults to <music_root>/_yamlo
    work_dir: Path | None = None
    # the library beets lays out, and the inbox for what it did not take
    library_dir: Path | None = None
    inbox_dir: Path | None = None
    # beets' configuration directory (config.yaml, library.db)
    beets_dir: Path | None = None
    # where yamlo writes its own beets config.yaml and overlays, when beets'
    # directory holds another tool's config: library.db is then the one
    # beets_library names
    beets_config_dir: Path | None = None
    # beets' import history; set it to the one another tool importing into
    # the same library uses, so neither imports the other's folders again
    beets_statefile: Path | None = None
    # older tools' move logs (globs), beside the work dir's own: where the
    # doubles page looks up the folder each copy came from
    move_logs: tuple[str, ...] = ()
    # where .torrent files are kept, by infohash
    torrents_dir: Path | None = None
    # no writing step starts, and a running one stops between steps, below
    # this much free space on the collection's volume
    min_free_bytes: int = TB
    # scratch space for splitting and converting (local disk is fastest)
    scratch_dir: Path = Path(tempfile.gettempdir())
    # parallel decodes and hashes
    workers: int = 4
    # where answers from MusicBrainz and Discogs are kept, so a run again
    # costs minutes, not hours; it grows to hundreds of MB over a large
    # collection: put it where that fits (default <data_dir>/http-cache)
    http_cache_dir: Path | None = None
    # every request must say who makes it: a signed-in person (the header
    # the reverse proxy's forward auth sets) or an agent token. Off for a
    # local run; on wherever the app is reachable by others
    require_identity: bool = False
    # folders at the collection's root that are not artists (shell patterns;
    # names starting with "." or "@" and yamlo's own folders always are)
    root_skip: tuple[str, ...] = ()
    # sent to MusicBrainz, Discogs and the rest; they ask for a contact
    user_agent: str = f"yamlo/{__version__} ( https://github.com/vulzscht/yamlo )"
    # a Discogs personal access token; without one Discogs is not asked
    # (it answers 401). Sent to api.discogs.com only, never shown
    discogs_token: str = field(default="", repr=False)
    # Navidrome: its address and an app user (Subsonic and native API). The
    # password is sent to that address only, never shown or logged
    navidrome_url: str = ""
    navidrome_user: str = ""
    navidrome_password: str = field(default="", repr=False)
    # Prowlarr: a search for a new release over its indexers. The key is sent
    # to that address only, never shown. `prowlarr_indexers`: the ids of the
    # ones to ask (none: every one that has music)
    prowlarr_url: str = ""
    prowlarr_api_key: str = field(default="", repr=False)
    prowlarr_indexers: tuple[int, ...] = ()
    # qBittorrent, which a found release is sent to, and the category that
    # puts it into the downloads folder. No user: it asks for no login here
    qbittorrent_url: str = ""
    qbittorrent_user: str = ""
    qbittorrent_password: str = field(default="", repr=False)
    qbittorrent_category: str = ""
    # the Lidarr intake: Lidarr's media folder (hard links to what the torrent
    # client seeds from the downloads folder). Both set: the `intake`
    # schedule runs; either unset: it is off
    intake_dir: Path | None = None
    downloads_dir: Path | None = None
    # "just play": folders played as they are, hard-linked here with a clean
    # cue sheet per disc image and a cover; a library of its own in a music
    # server that reads cue sheets. On the collection's filesystem; unset: off
    play_dir: Path | None = None
    # what is needed to make the library again from its sources (rebuild)
    rebuild_dir: Path | None = None

    @property
    def app_db(self) -> Path:
        return self.data_dir / "app.db"


def _path(name: str) -> Path | None:
    v = os.environ.get(name, "").strip()
    return Path(v) if v else None


def _port(name: str, default: int) -> int:
    """A port number from the environment. Kubernetes sets <SERVICE>_PORT to
    tcp://<address>:<port> in every pod of a namespace with that Service
    (service links), so a Service named yamlo sets YAMLO_PORT: such a value
    is not a setting, and the default holds."""
    v = os.environ.get(name, "").strip()
    if not v or v.startswith(("tcp://", "udp://", "sctp://")):
        return default
    try:
        return int(v)
    except ValueError:
        raise SystemExit(f"{name} must be a port number") from None


def load() -> Settings:
    music = _path("YAMLO_MUSIC_ROOT")
    return Settings(
        data_dir=_path("YAMLO_DATA_DIR") or Path("./data"),
        beets_library=_path("YAMLO_BEETS_LIBRARY"),
        music_root=music,
        host=os.environ.get("YAMLO_HOST", "0.0.0.0"),
        port=_port("YAMLO_PORT", 8080),
        worker_stale_seconds=int(os.environ.get("YAMLO_WORKER_STALE_SECONDS", "120")),
        worker_poll_seconds=float(os.environ.get("YAMLO_WORKER_POLL_SECONDS", "5")),
        work_dir=_path("YAMLO_WORK_DIR") or (music / "_yamlo" if music else None),
        library_dir=_path("YAMLO_LIBRARY_DIR"),
        inbox_dir=_path("YAMLO_INBOX_DIR"),
        beets_dir=_path("YAMLO_BEETS_DIR"),
        beets_config_dir=_path("YAMLO_BEETS_CONFIG_DIR"),
        beets_statefile=_path("YAMLO_BEETS_STATEFILE"),
        move_logs=tuple(p.strip() for p in os.environ.get("YAMLO_MOVE_LOGS", "").split(",") if p.strip()),
        torrents_dir=_path("YAMLO_TORRENTS_DIR"),
        min_free_bytes=int(float(os.environ.get("YAMLO_MIN_FREE_BYTES", str(TB)))),
        scratch_dir=_path("YAMLO_SCRATCH_DIR") or Path(tempfile.gettempdir()),
        workers=int(os.environ.get("YAMLO_WORKERS", "4")),
        user_agent=os.environ.get("YAMLO_USER_AGENT", "").strip() or Settings.user_agent,
        discogs_token=os.environ.get("YAMLO_DISCOGS_TOKEN", "").strip(),
        navidrome_url=os.environ.get("YAMLO_NAVIDROME_URL", "").strip().rstrip("/"),
        navidrome_user=os.environ.get("YAMLO_NAVIDROME_USER", "").strip(),
        navidrome_password=os.environ.get("YAMLO_NAVIDROME_PASSWORD", ""),
        prowlarr_url=os.environ.get("YAMLO_PROWLARR_URL", "").strip().rstrip("/"),
        prowlarr_api_key=os.environ.get("YAMLO_PROWLARR_API_KEY", "").strip(),
        prowlarr_indexers=tuple(int(p) for p in os.environ.get("YAMLO_PROWLARR_INDEXERS", "").split(",") if p.strip()),
        qbittorrent_url=os.environ.get("YAMLO_QBITTORRENT_URL", "").strip().rstrip("/"),
        qbittorrent_user=os.environ.get("YAMLO_QBITTORRENT_USER", "").strip(),
        qbittorrent_password=os.environ.get("YAMLO_QBITTORRENT_PASSWORD", ""),
        qbittorrent_category=os.environ.get("YAMLO_QBITTORRENT_CATEGORY", "").strip(),
        intake_dir=_path("YAMLO_INTAKE_DIR"),
        downloads_dir=_path("YAMLO_DOWNLOADS_DIR"),
        play_dir=_path("YAMLO_PLAY_DIR"),
        rebuild_dir=_path("YAMLO_REBUILD_DIR"),
        http_cache_dir=_path("YAMLO_HTTP_CACHE_DIR"),
        require_identity=os.environ.get("YAMLO_REQUIRE_IDENTITY", "").strip().lower() in ("1", "true", "yes", "on"),
        root_skip=tuple(p.strip() for p in os.environ.get("YAMLO_ROOT_SKIP", "").split(",") if p.strip()),
    )
