"""What identification reads from an album folder itself: every audio
file's tags and length, the rip logs' Disc IDs and the cues' CATALOG
barcodes. Read-only: files are opened for reading only.

`folder_facts(folder)` ->
  {"folder", "err": None | "missing",
   "files": [{"p" (path under the folder), "ext", "len" (s), "sr", "samples",
              "tn", "dn", "title", "artist", "albumartist", "album", "date",
              "err" (the exception type, when mutagen could not read it)}],
   "tocs": [{"on", "discid", "toc"}], "barcodes": [{"on", "barcode"}]}
"""

import os

from mutagen import File as MFile

from ..text import AUDIO_EXTS, SKIP_DIRS, decode_text, ext_of, junk_name, read_tags
from .toc import CATALOG, log_tocs

# scans and extras: no audio, no rip log of this disc
SKIP = {"artwork", "scans", "scan", "covers", "cover", "art"}
TAGS = {"tn": "track", "dn": "disc", "title": "title", "artist": "artist", "albumartist": "albumartist",
        "album": "album", "date": "date"}  # fmt: skip


def file_facts(path: str, rel: str) -> dict:
    rec: dict = {"p": rel, "ext": ext_of(path)}
    try:
        f = MFile(path)
    except Exception as e:  # noqa: BLE001  (the type only)
        rec["err"] = type(e).__name__
        return rec
    if f is None:
        rec["err"] = "unknown format"
        return rec
    info = f.info
    rec["len"] = round(getattr(info, "length", 0) or 0, 2)
    rec["sr"] = getattr(info, "sample_rate", None)
    rec["samples"] = getattr(info, "total_samples", None)
    try:
        _, tags, _, _ = read_tags(f)
    except Exception as e:  # noqa: BLE001
        rec["err"] = type(e).__name__
        tags = {}
    for k, t in TAGS.items():
        rec[k] = tags.get(t) or None
    return rec


def folder_facts(folder: str) -> dict:
    out: dict = {"folder": folder, "files": [], "tocs": [], "barcodes": [], "err": None}
    if not os.path.isdir(folder):
        out["err"] = "missing"
        return out
    for root, dirs, files in os.walk(folder):
        dirs[:] = sorted(
            d for d in dirs if d.lower() not in SKIP and d not in SKIP_DIRS and not d.startswith((".", "@"))
        )
        for name in sorted(files):
            if name.startswith(".") or junk_name(name):
                continue
            p = os.path.join(root, name)
            rel = os.path.relpath(p, folder)
            ext = ext_of(name)
            if ext == "log":
                for did, toc in log_tocs(p):
                    out["tocs"].append({"on": rel, "discid": did, "toc": toc})
            elif ext == "cue":
                try:
                    with open(p, "rb") as fh:
                        text, _ = decode_text(fh.read(1 << 20))
                except OSError:
                    continue
                m = CATALOG.search(text)
                if m:
                    out["barcodes"].append({"on": rel, "barcode": m.group(1)})
            elif ext in AUDIO_EXTS:
                out["files"].append(file_facts(p, rel))
    return out
