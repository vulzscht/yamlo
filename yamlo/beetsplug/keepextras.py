"""Keep an album's .torrent when beets imports it.

beets moves the audio and one cover; filetote (beets-filetote) brings the
artwork, rip logs and cue sheets along. The .torrent is the one thing left:
it usually sits ABOVE the album, next to the folder it downloads, often in
a folder shared by a whole collection, where filetote does not look. It is
kept to download the release again after a disk failure.

It is COPIED (one torrent often covers several albums) to
<store>/<infohash>.torrent; the album gets a flexible attribute `torrents`
(infohashes, ";"-separated), and <store>/index.tsv gets a row per album:
infohash, the torrent's file name and its name inside, the album's id,
MusicBrainz id and folder, the source. `beet ls -a torrents::.` lists the
albums that have one.

Which torrent is the album's, looking from the source folder up to its area
(the first folder under the collection's root): one whose content folder
<its folder>/<its name> holds the source folder, or one lying in the album's
own folder that names the folder or lists its files. Never "a torrent that
happens to be nearby". Torrents that match no album are copied by the
torrents step, unlinked.

Config (`keepextras:`): `store` (where torrents are kept) and `root` (the
collection's root); without a store it does nothing.
"""

import csv
import hashlib
import os
import re
import shutil
from datetime import UTC, datetime

from beets.plugins import BeetsPlugin

DISC_DIR = re.compile(r"^\s*[\[(]?\s*(cd|disc|disk|диск)\s*[-_.]?\s*\d+", re.I)


# ---- bencode, just enough to read a .torrent and hash its info dict


def _bdecode(b, i):
    c = b[i : i + 1]
    if c == b"i":
        j = b.index(b"e", i)
        return int(b[i + 1 : j]), j + 1
    if c == b"l":
        i, out = i + 1, []
        while b[i : i + 1] != b"e":
            v, i = _bdecode(b, i)
            out.append(v)
        return out, i + 1
    if c == b"d":
        i, out = i + 1, {}
        while b[i : i + 1] != b"e":
            k, i = _bdecode(b, i)
            start = i
            v, i = _bdecode(b, i)
            out[k] = v
            if k == b"info":
                out[b"__info_span__"] = (start, i)
        return out, i + 1
    j = b.index(b":", i)
    n = int(b[i:j])
    return b[j + 1 : j + 1 + n], j + 1 + n


def read_torrent(path):
    """(infohash, name, [file basenames]) or None."""
    try:
        with open(path, "rb") as fh:
            b = fh.read(16 << 20)
        d, _ = _bdecode(b, 0)
        a, z = d[b"__info_span__"]
        info = d[b"info"]
    except Exception:  # noqa: BLE001 -- not a torrent we can read
        return None
    dec = lambda x: x.decode("utf-8", "replace") if isinstance(x, bytes) else str(x)  # noqa: E731
    name = dec(info.get(b"name.utf-8", info.get(b"name", b"")))
    files = [name]
    for f in info.get(b"files", []):
        parts = f.get(b"path.utf-8", f.get(b"path", []))
        if parts:
            files.append(dec(parts[-1]))
    return hashlib.sha1(b[a:z]).hexdigest(), name, files


class KeepExtras(BeetsPlugin):
    def __init__(self):
        super().__init__()
        self.config.add({"store": "", "root": ""})
        self.register_listener("import_task_files", self.files)

    def files(self, session, task):
        if (
            not self.config["store"].get(str)
            or not getattr(task, "is_album", False)
            or getattr(task, "album", None) is None
        ):
            return
        # old_paths: where the files were before this import moved them
        src = [os.fsdecode(p) for p in (getattr(task, "old_paths", None) or [])]
        dirs = sorted({os.fsdecode(p) for p in (getattr(task, "paths", None) or [])}) or sorted(
            {os.path.dirname(p) for p in src}
        )
        items = task.imported_items()
        if not items or not dirs:
            return
        dest = os.path.dirname(os.fsdecode(items[0].path))
        try:
            self.keep_torrents(task.album, dirs, src, dest)
        except Exception as e:  # noqa: BLE001 -- never fail an import over a torrent
            self._log.warning("torrents for {}: {}", dest, e)

    # ---- torrents

    def _area_root(self, d):
        """<root>/<area>: the first folder under the collection's root; the
        search for a torrent goes no higher."""
        root = self.config["root"].get(str).rstrip(os.sep)
        if root and d.startswith(root + os.sep):
            area = d[len(root) + 1 :].split(os.sep, 1)[0]
            return os.path.join(root, area)
        parts = d.split(os.sep)
        return os.sep.join(parts[:3]) if len(parts) >= 3 else d

    def keep_torrents(self, album, dirs, src, dest):
        names = {os.path.basename(p) for p in src}
        for d in dirs:
            try:
                names |= set(os.listdir(d))  # cue, log, the image that was split
            except OSError:
                pass
        homes = set(dirs) | {os.path.dirname(d) for d in dirs if DISC_DIR.match(os.path.basename(d))}
        cands, seen = [], set()
        for d in dirs:
            top, cur = self._area_root(d), d
            while True:
                try:
                    for f in os.listdir(cur):
                        p = os.path.join(cur, f)
                        if f.lower().endswith(".torrent") and p not in seen:
                            seen.add(p)
                            cands.append(p)
                except OSError:
                    pass
                if cur == top or os.path.dirname(cur) == cur:
                    break
                cur = os.path.dirname(cur)
        store = self.config["store"].as_filename()
        kept = []
        for p in cands:
            t = read_torrent(p)
            if not t:
                continue
            infohash, tname, tfiles = t
            tdir = os.path.dirname(p)
            # the torrent's content is the folder <tdir>/<tname>, and the
            # album came from inside it (the usual layout)
            beside = any(
                os.path.join(tdir, tname) == d or d.startswith(os.path.join(tdir, tname) + os.sep) for d in dirs
            )
            # or the torrent lies in the album's own folder and names it or its files
            inside = tdir in homes and (tname in {os.path.basename(h) for h in homes} or names & set(tfiles))
            if not (beside or inside):
                continue
            os.makedirs(store, exist_ok=True)
            target = os.path.join(store, f"{infohash}.torrent")
            if not os.path.exists(target):
                shutil.copy2(p, target)
            kept.append(infohash)
            with open(os.path.join(store, "index.tsv"), "a", encoding="utf-8", newline="") as fh:
                csv.writer(fh, delimiter="\t").writerow(
                    [
                        datetime.now(UTC).isoformat(timespec="seconds"),
                        infohash,
                        os.path.basename(p),
                        tname,
                        album.id,
                        album.mb_albumid or "",
                        dest,
                        p,
                    ]
                )
        if kept:
            old = [x for x in (album.get("torrents") or "").split(";") if x]
            album["torrents"] = ";".join(sorted(set(old) | set(kept)))
            album.store()
            self._log.info("torrents: {} kept for {}", len(kept), dest)
