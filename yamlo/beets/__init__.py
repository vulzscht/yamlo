"""beets, the tagging engine: its configuration written from yamlo's
settings, and a runner for `beet import`.

The base configuration:
- One path format for everything:
  `$albumartist/$original_year - $album%aunique{}/[$disc-]$track $title`.
- An album filed as whole discs is not in beets' database: tracks of the
  same title get a folder of their own beside it (apart).
- Imports copy by default; the overlays say otherwise.
- `import -q` takes strong matches only and leaves the rest where it is.
- The same album title is not a duplicate: only the same MusicBrainz
  release is, and the pressings plugin refuses a second copy of one.
- Covers come only from a cover-named file in the folder or from the Cover
  Art Archive, keyed by the release: never a search by artist and title,
  which hands back other albums' covers. The coverretry plugin asks the
  archive again when a request fails.
- Artwork, rip logs and cue sheets travel with the album, into artwork/
  and rip/ (filetote), from the album's own folders only (ownextras).
- Tracks numbered by a record's sides (A1, A2, B1) are matched in that
  order (sides).

Overlays (`beet -c <overlay>`):
  move        move instead of copy (a collection's own folders)
  identified  move; an exact Disc ID or barcode makes distance 0.4 strong
              enough, while missing or extra tracks cap it at medium
  picked      move; the release a person picked is taken unless it is no
              match at all, missing or extra tracks included
  kept        picked, with the doubles check off: a copy a person kept on
              the Doubles page beside the library's
  intake      hard-link, write nothing (a seeding torrent's files), take
              as-is what does not match, no doubles check
"""

import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import yaml

PLUGIN_DIR = str(Path(__file__).resolve().parent.parent / "beetsplug")

PLUGINS = ["musicbrainz", "chroma", "fetchart", "coverretry", "embedart", "replaygain", "inline", "pressings",
           "movelog", "filetote", "ownextras", "keepextras", "sides", "apart"]  # fmt: skip

EXTRAS = (".jpg .jpeg .png .gif .bmp .tif .tiff .webp .pdf .log .cue .JPG .JPEG .PNG .GIF .BMP .TIF .TIFF "
          ".WEBP .PDF .LOG .CUE .Jpg .Log .Cue")  # fmt: skip

OVERLAYS = {
    "move": {"import": {"copy": False, "move": True}},
    "identified": {
        "import": {"copy": False, "move": True},
        "match": {"strong_rec_thresh": 0.4, "max_rec": {"missing_tracks": "medium", "unmatched_tracks": "medium"}},
    },
    "picked": {
        "import": {"copy": False, "move": True},
        "match": {"strong_rec_thresh": 0.9, "max_rec": {"missing_tracks": "strong", "unmatched_tracks": "strong"}},
    },
    "kept": {
        "import": {"copy": False, "move": True},
        "match": {"strong_rec_thresh": 0.9, "max_rec": {"missing_tracks": "strong", "unmatched_tracks": "strong"}},
        "pressings": {"doubles": False},
    },
    "intake": {
        "import": {"copy": False, "move": False, "hardlink": True, "write": False, "quiet_fallback": "asis"},
        "pressings": {"doubles": False},
        "embedart": {"auto": False},
        "replaygain": {"auto": False},
    },
}


def base_config(library_dir: str, library_db: str, music_root: str = "", torrents_dir: str = "",
                plugins: list[str] | None = None, app_db: str = "") -> dict:  # fmt: skip
    plugins = plugins if plugins is not None else PLUGINS
    folder = "$albumartist/%if{$original_year,$original_year - }$album%aunique{}"
    path = f"{folder}{'$apart' if 'apart' in plugins else ''}/%if{{$multidisc,$disc-}}$track $title"
    rip = "$albumpath/rip/$subpath$old_filename"
    return {
        "directory": library_dir,
        "library": library_db,
        "plugins": plugins,
        "pluginpath": [PLUGIN_DIR],
        "import": {
            "write": True,
            "copy": True,
            "move": False,
            "quiet_fallback": "skip",
            "none_rec_action": "skip",
            "incremental": True,
            "incremental_skip_later": True,
            "resume": False,
            "duplicate_keys": {"album": "albumartist album mb_albumid"},
            "duplicate_action": "keep",
        },
        "paths": {"default": path, "comp": path, "singleton": "$artist/Non-Album/$title"},
        "item_fields": {"multidisc": "1 if disctotal > 1 else 0"},
        # chroma is a second metadata source; without this, every MusicBrainz
        # candidate for untagged files pays a penalty that keeps an exact
        # match out of "strong"
        "musicbrainz": {
            "data_source_mismatch_penalty": 0.0,
            "extra_tags": ["catalognum", "label", "country", "year", "media"],
            "search_limit": 15,
        },  # fmt: skip
        "pressings": {"margin": 0.02},
        "chroma": {"auto": True},
        "fetchart": {"auto": True, "sources": ["filesystem", "coverart"], "cautious": True, "minwidth": 300},
        "embedart": {"auto": True, "maxwidth": 1000},
        "replaygain": {"auto": True, "backend": "ffmpeg", "overwrite": False},
        "filetote": {
            "extensions": EXTRAS,
            "paths": {
                **{f"ext:{e}": rip for e in (".log", ".LOG", ".Log", ".cue", ".CUE", ".Cue")},
                "filetote:default": "$albumpath/artwork/$subpath$old_filename",
            },  # fmt: skip
        },
        "apart": {"db": app_db, "folder": folder},
        "keepextras": {"store": torrents_dir, "root": music_root},
    }


@dataclass
class Beets:
    """beets with its config directory (BEETSDIR) written by yamlo."""

    config_dir: str
    library_dir: str
    music_root: str = ""
    torrents_dir: str = ""
    plugins: list[str] | None = None
    env: dict[str, str] = field(default_factory=dict)
    # beets' database; by default config_dir/library.db
    library_db: str = ""
    # beets' import history (what `incremental` skips); by default
    # config_dir/state.pickle. Another tool importing into the same library
    # shares it, or each would import the other's folders again
    statefile: str = ""
    # yamlo's database, which lists the albums filed as whole discs
    app_db: str = ""

    def __post_init__(self) -> None:
        os.makedirs(self.config_dir, exist_ok=True)
        self.library_db = self.library_db or os.path.join(self.config_dir, "library.db")
        cfg = base_config(self.library_dir, self.library_db, self.music_root, self.torrents_dir, self.plugins,
                          self.app_db)  # fmt: skip
        if self.statefile:
            cfg["statefile"] = self.statefile
        self._write("config.yaml", cfg)
        for name, overlay in OVERLAYS.items():
            self._write(f"{name}.yaml", overlay)

    def _write(self, name: str, data: dict) -> None:
        tmp = os.path.join(self.config_dir, f".{name}.tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            yaml.safe_dump(data, fh, allow_unicode=True, sort_keys=False)
        os.replace(tmp, os.path.join(self.config_dir, name))

    def overlay(self, name: str) -> str:
        return os.path.join(self.config_dir, f"{name}.yaml")

    def run(self, args: list[str], logs: dict[str, str] | None = None, timeout: int = 6 * 3600):
        """`beet [args]` with this config; logs: {"movelog"|"ambiguous"|"doubles": path}."""
        env = dict(os.environ, BEETSDIR=self.config_dir, **self.env)
        for k, var in (("movelog", "BEETS_MOVELOG"), ("ambiguous", "BEETS_AMBIGUOUS"), ("doubles", "BEETS_DOUBLES")):
            if logs and logs.get(k):
                env[var] = logs[k]
        return subprocess.run(["beet", *args], env=env, capture_output=True, text=True, timeout=timeout)

    def import_folders(self, folders: list[str], overlay: str = "move", logs: dict[str, str] | None = None,
                       sets: dict[str, str] | None = None, search_ids: list[str] = (), as_is: bool = False,
                       flat: bool = False, decided: bool = False, log_file: str | None = None,
                       from_library: bool = False):  # fmt: skip
        """`beet -c <overlay> import -q` over the folders. decided: a person's
        (or an auto-pick's) decision, so beets' incremental history must not
        skip it (-I). from_library: the "folders" are beets queries, and the
        albums they match are imported again where they are (-L)."""
        args = ["-c", self.overlay(overlay), "import", "-q"]
        if from_library:
            args.append("-L")
        if decided:
            args.append("-I")
        if log_file:
            args += ["-l", log_file]
        if flat:
            args.append("--flat")
        if as_is:
            args.append("-A")
        for i in search_ids:
            args += ["--search-id", i]
        for k, v in (sets or {}).items():
            args += ["--set", f"{k}={v}"]
        return self.run(args + list(folders), logs)
