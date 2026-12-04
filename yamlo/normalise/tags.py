"""The tags and cover of a source, as Vorbis-style names, for its outputs."""

import os

import mutagen
from mutagen.apev2 import APEv2

from ..text import COVER_NAMES, fix_mojibake, read_tags

# normalised keys (text.read_tags) to Vorbis comments
VORBIS = {"artist": "ARTIST", "albumartist": "ALBUMARTIST", "album": "ALBUM", "title": "TITLE",
          "date": "DATE", "genre": "GENRE", "mb_albumid": "MUSICBRAINZ_ALBUMID",
          "mb_trackid": "MUSICBRAINZ_TRACKID", "mb_releasegroupid": "MUSICBRAINZ_RELEASEGROUPID",
          "mb_artistid": "MUSICBRAINZ_ARTISTID", "acoustid": "ACOUSTID_ID"}  # fmt: skip
APE_RENAME = {"YEAR": "DATE", "TRACK": "TRACKNUMBER", "DISC": "DISCNUMBER", "ALBUM ARTIST": "ALBUMARTIST",
              "ALBUMARTIST": "ALBUMARTIST", "MUSICBRAINZ_ALBUMARTISTID": "MUSICBRAINZ_ALBUMARTISTID"}  # fmt: skip
# the image's own: a whole-disc cue, log, gain or encoder note is wrong on a track
DROP = {
    "CUESHEET",
    "LOG",
    "EAC LOG",
    "REPLAYGAIN_TRACK_GAIN",
    "REPLAYGAIN_TRACK_PEAK",
    "REPLAYGAIN_ALBUM_GAIN",
    "REPLAYGAIN_ALBUM_PEAK",
    "ENCODER",
    "TOOL NAME",
    "TOOL VERSION",
    "MP3GAIN_MINMAX",
    "MP3GAIN_ALBUM_MINMAX",
}


def source_tags(path: str | None) -> tuple[dict[str, list[str]], bytes | None]:
    """(Vorbis-style tags {KEY: [values]}, cover bytes or None) of any
    source. APEv2 and Vorbis are copied whole; anything else via read_tags."""
    out: dict[str, list[str]] = {}
    cover = None
    if not path:
        return out, None
    try:
        f = mutagen.File(path)
    except Exception:  # noqa: BLE001
        return out, None
    if f is None:
        return out, None
    t = f.tags
    if isinstance(t, APEv2):
        for k, v in t.items():
            key = k.upper()
            if key.startswith("COVER ART"):
                if cover is None and getattr(v, "kind", 0) == 1:
                    cover = v.value.split(b"\x00", 1)[-1]
                continue
            if getattr(v, "kind", 0) != 0 or key in DROP:
                continue
            out[APE_RENAME.get(key, key)] = [fix_mojibake(x) for x in v]
    elif t is not None and hasattr(t, "items") and not hasattr(t, "getall") and type(t).__name__ != "MP4Tags":
        # Vorbis comments (MP4 tags are dict-like too)
        for k, v in t.items():
            key = k.upper()
            if key in DROP or key == "METADATA_BLOCK_PICTURE":
                continue
            out[key] = [fix_mojibake(x) for x in (v if isinstance(v, list) else [v])]
        pics = getattr(f, "pictures", None)
        if pics:
            cover = pics[0].data
    else:
        _, norm, _, _ = read_tags(f)
        for k, v in norm.items():
            if k in VORBIS:
                out[VORBIS[k]] = [fix_mojibake(v)]
        for k, key in (("track", "TRACKNUMBER"), ("disc", "DISCNUMBER")):
            if norm.get(k):
                out[key] = [norm[k]]
        if t is not None and hasattr(t, "getall"):
            apic = t.getall("APIC")
            if apic:
                cover = apic[0].data
        elif t is not None and hasattr(t, "get") and t.get("covr"):  # MP4 (ALAC)
            cover = bytes(t.get("covr")[0])
    for key, total in (("TRACKNUMBER", "TRACKTOTAL"), ("DISCNUMBER", "DISCTOTAL")):
        if key in out and "/" in out[key][0]:
            n, _, of = out[key][0].partition("/")
            out[key] = [n.strip()]
            if of.strip() and total not in out:
                out[total] = [of.strip()]
    return out, cover


def save_cover(dirpath: str, cover: bytes | None, names_here, tmp_prefix: str) -> tuple[str, str] | None:
    """A cover found inside a source, as cover.jpg/png beside the tracks, so a
    tagger's filesystem source finds it. Never overwrites one that is there.
    Written under a temporary name; returns (temporary, final)."""
    if not cover or any(COVER_NAMES.match(n) for n in names_here):
        return None
    ext = "png" if cover[:8] == b"\x89PNG\r\n\x1a\n" else "jpg"
    p = os.path.join(dirpath, f"cover.{ext}")
    if os.path.exists(p):
        return None
    tmp = os.path.join(dirpath, f"{tmp_prefix}cover.{ext}")
    with open(tmp, "wb") as fh:
        fh.write(cover)
    return tmp, p
