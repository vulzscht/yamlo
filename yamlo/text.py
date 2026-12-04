"""Names, encodings and tags: what every other module needs to read a rip.

Mostly kept as the original inventory tool had them; each rule here came
from a real collection (Russian rips of the 2000s with CP1251 tags, NAS
index folders, macOS litter)."""

import re
import subprocess

from mutagen.apev2 import APEv2
from mutagen.asf import ASFTags
from mutagen.id3 import ID3
from mutagen.mp4 import MP4Tags

AUDIO_EXTS = {
    "mp3",
    "mp2",
    "flac",
    "m4a",
    "m4b",
    "mp4",
    "aac",
    "alac",
    "ape",
    "wv",
    "tta",
    "tak",
    "ofr",
    "wav",
    "aif",
    "aiff",
    "ogg",
    "oga",
    "opus",
    "wma",
    "dsf",
    "dff",
    "mpc",
    "shn",
    "mka",
    "ac3",
    "dts",
}
# Formats a music server such as Navidrome does not scan: only these are
# converted (to FLAC). Everything else keeps its format, and a disc image is
# split in its own codec where an encoder exists.
TO_FLAC = {"tta", "ofr", "dff"}
LOSSLESS_CODECS = {"flac", "alac", "ape", "wavpack", "tta", "tak", "optimfrog", "shorten", "pcm", "dsd"}
IMAGE_EXTS = {"jpg", "jpeg", "png", "gif", "bmp", "tif", "tiff", "webp"}
COVER_NAMES = re.compile(r"^(cover|folder|front|album|albumart\w*)\.(jpe?g|png|webp)$", re.I)
DISC_DIR = re.compile(r"^\s*[\[(]?\s*(cd|disc|disk|диск)\s*[-_.]?\s*\d+", re.I)
# never descended into: a NAS's own index and recycle folders, macOS litter
SKIP_DIRS = {
    "@eaDir",
    "#recycle",
    "#snapshot",
    ".AppleDB",
    ".AppleDouble",
    ".TemporaryItems",
    ".Trashes",
    ".Spotlight-V100",
    ".fseventsd",
    "lost+found",
}


def split_areas(s: str) -> list[str]:
    """A comma-separated list of folder names, where a comma followed by a
    space is part of a name ("Emerson, Lake & Palmer")."""
    return [a for a in re.split(r",(?! )", s) if a]


def run(cmd: list[str], timeout: int = 120) -> tuple[int, str, str]:
    """(returncode, stdout, stderr) as text; returncode -1 when it could not
    run at all. Broken files are data, not crashes."""
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout)
        return r.returncode, r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        return -1, "", f"timeout after {timeout}s"
    except OSError as e:
        return -1, "", type(e).__name__


def ext_of(name: str) -> str:
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def junk_name(name: str) -> bool:
    """macOS resource forks (._x.mp3 looks like audio and is not) and a
    Synology NAS's @syno* stream files."""
    return name.startswith("._") or "@syno" in name or name == ".DS_Store"


def cyr(s: str) -> int:
    return sum(1 for c in s if "Ѐ" <= c <= "ӿ")


def mojibake(s: str) -> str:
    """Cyrillic decoded with the wrong code page:
      utf8    UTF-8 bytes read as Latin-1:      'ÐÐ¸Ð½Ð¾'  -> 'Кино'
      cp1251  CP1251 bytes read as Latin-1/1252: 'Êèíî'   -> 'Кино'
      lost    already flattened to '????': not recoverable from the tag
    Western names with a few accents (Björk, Mötley Crüe) are not flagged:
    mis-decoded Cyrillic is almost all high Latin-1 letters."""
    if not s or cyr(s):
        return ""
    letters = sum(1 for c in s if c.isalpha())
    high = sum(1 for c in s if "À" <= c <= "ÿ")
    if high >= 3 and high >= 0.5 * letters:
        # the reader may have used Latin-1 (ID3) or CP1252 (Windows taggers);
        # they differ only in 0x80-0x9F, so try both
        for wrong in ("latin-1", "cp1252"):
            try:
                if cyr(s.encode(wrong).decode("utf-8")) >= 2:
                    return "utf8"
            except (UnicodeEncodeError, UnicodeDecodeError):
                pass
        for wrong in ("cp1252", "latin-1"):
            try:
                if cyr(s.encode(wrong).decode("cp1251")) >= 0.8 * high:
                    return "cp1251"
            except (UnicodeEncodeError, UnicodeDecodeError):
                pass
    q = s.count("?")
    if q >= 3 and q >= letters:
        return "lost"
    return ""


def decode_text(b: bytes) -> tuple[str, str]:
    """(text, encoding) of a cue sheet, rip log or NFO: a BOM first, then
    UTF-8, else CP1251 (what Russian rips mostly used)."""
    if b.startswith(b"\xef\xbb\xbf"):
        return b[3:].decode("utf-8", "replace"), "utf-8-bom"
    if b.startswith((b"\xff\xfe", b"\xfe\xff")):
        return b.decode("utf-16", "replace"), "utf-16"
    try:
        return b.decode("utf-8"), ("ascii" if b.isascii() else "utf-8")
    except UnicodeDecodeError:
        return b.decode("cp1251", "replace"), "cp1251"


# --- tags: one normalised dict whatever the container ------------------------

KEYS = (
    "artist",
    "albumartist",
    "album",
    "title",
    "track",
    "disc",
    "date",
    "genre",
    "mb_albumid",
    "mb_trackid",
    "mb_releasegroupid",
    "mb_artistid",
    "acoustid",
    "rg",
)
ID3_TEXT = {
    "TPE1": "artist",
    "TPE2": "albumartist",
    "TALB": "album",
    "TIT2": "title",
    "TRCK": "track",
    "TPOS": "disc",
    "TDRC": "date",
    "TYER": "date",
    "TCON": "genre",
}
ID3_TXXX = {
    "musicbrainz album id": "mb_albumid",
    "musicbrainz release group id": "mb_releasegroupid",
    "musicbrainz artist id": "mb_artistid",
    "acoustid id": "acoustid",
    "replaygain_track_gain": "rg",
}
# Vorbis comments, APEv2 and ffprobe's format tags, lower-cased
PLAIN = {
    "artist": "artist",
    "albumartist": "albumartist",
    "album artist": "albumartist",
    "album_artist": "albumartist",
    "album": "album",
    "title": "title",
    "tracknumber": "track",
    "track": "track",
    "discnumber": "disc",
    "disc": "disc",
    "date": "date",
    "year": "date",
    "genre": "genre",
    "musicbrainz_albumid": "mb_albumid",
    "musicbrainz album id": "mb_albumid",
    "musicbrainz_trackid": "mb_trackid",
    "musicbrainz track id": "mb_trackid",
    "musicbrainz_releasegroupid": "mb_releasegroupid",
    "musicbrainz_artistid": "mb_artistid",
    "acoustid_id": "acoustid",
    "acoustid id": "acoustid",
    "replaygain_track_gain": "rg",
}
MP4 = {
    "\xa9ART": "artist",
    "aART": "albumartist",
    "\xa9alb": "album",
    "\xa9nam": "title",
    "\xa9day": "date",
    "\xa9gen": "genre",
    "----:com.apple.iTunes:MusicBrainz Album Id": "mb_albumid",
    "----:com.apple.iTunes:MusicBrainz Track Id": "mb_trackid",
    "----:com.apple.iTunes:MusicBrainz Release Group Id": "mb_releasegroupid",
    "----:com.apple.iTunes:MusicBrainz Artist Id": "mb_artistid",
    "----:com.apple.iTunes:Acoustid Id": "acoustid",
    "----:com.apple.iTunes:replaygain_track_gain": "rg",
}
ASF = {
    "author": "artist",
    "wm/albumartist": "albumartist",
    "wm/albumtitle": "album",
    "title": "title",
    "wm/tracknumber": "track",
    "wm/partofset": "disc",
    "wm/year": "date",
    "wm/genre": "genre",
    "musicbrainz/album id": "mb_albumid",
    "musicbrainz/track id": "mb_trackid",
    "musicbrainz/release group id": "mb_releasegroupid",
    "acoustid/id": "acoustid",
    "replaygain_track_gain": "rg",
}


def _txt(v) -> str:
    if isinstance(v, bytes):
        return v.decode("utf-8", "replace")
    return str(v)


def _put(out: dict, key: str | None, values) -> None:
    vals = [_txt(v).strip("\x00 ").strip() for v in values]
    vals = [v for v in vals if v]
    if key and vals and key not in out:
        out[key] = "; ".join(vals)


def read_tags(f) -> tuple[str, dict[str, str], bool, bool]:
    """(tag type, {normalised key: text}, has a cover, has a cuesheet) of a mutagen file."""
    t, out, cover, cue = f.tags, {}, False, False
    if t is None:
        tag_type = "none"
    elif isinstance(t, ID3):
        v = getattr(t, "version", (2, 4, 0))
        tag_type = "id3v1" if v[0] == 1 else f"id3v2.{v[1]}"
        for fr in t.values():
            fid = fr.FrameID
            if fid in ID3_TEXT:
                _put(out, ID3_TEXT[fid], [str(x) for x in getattr(fr, "text", [])])
            elif fid == "TXXX":
                _put(out, ID3_TXXX.get(fr.desc.lower()), fr.text)
            elif fid == "UFID" and fr.owner == "http://musicbrainz.org":
                _put(out, "mb_trackid", [fr.data])
            elif fid == "APIC":
                cover = True
    elif isinstance(t, MP4Tags):
        tag_type = "mp4"
        for k, v in t.items():
            if k in ("trkn", "disk") and v:
                n, of = v[0]
                _put(out, "track" if k == "trkn" else "disc", [f"{n}/{of}" if of else str(n)])
            elif k == "covr":
                cover = bool(v)
            else:
                _put(out, MP4.get(k), v if isinstance(v, list) else [v])
    elif isinstance(t, APEv2):
        tag_type = "apev2"
        for k, v in t.items():
            kl = k.lower()
            if kl.startswith("cover art"):
                cover = True
            elif kl == "cuesheet":
                cue = True
            elif getattr(v, "kind", 0) == 0:  # TEXT
                _put(out, PLAIN.get(kl), list(v))
    elif isinstance(t, ASFTags):
        tag_type = "asf"
        for k, vs in t.as_dict().items():
            if k.lower() == "wm/picture":
                cover = True
            else:
                _put(out, ASF.get(k.lower()), [getattr(x, "value", x) for x in vs])
    elif hasattr(t, "keys"):  # Vorbis comments: FLAC, Ogg, Opus
        tag_type = "vorbis"
        for k, v in t.items() if hasattr(t, "items") else []:
            kl = k.lower()
            if kl == "metadata_block_picture":
                cover = True
            elif kl == "cuesheet":
                cue = True
            else:
                _put(out, PLAIN.get(kl), v if isinstance(v, list) else [v])
    else:
        tag_type = type(t).__name__.lower()
    if getattr(f, "pictures", None):  # FLAC picture blocks
        cover = True
    if getattr(f, "cuesheet", None):  # FLAC CUESHEET block
        cue = True
    return tag_type, out, cover, cue


def alac_empty_tail(path: str) -> bool:
    """True when an ALAC's last packet carries no audio: a few bytes, the
    frame some encoders end on (ffmpeg: "invalid samples per frame: 0")."""
    rc, out, _ = run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "packet=size", "-of", "csv=p=0", path],
        timeout=600,
    )
    last = out.split()[-1:] if rc == 0 else []
    return bool(last) and last[0].isdigit() and int(last[0]) <= 16


def fix_mojibake(s: str) -> str:
    """The inverse of `mojibake`: the Cyrillic the text would have been."""
    kind = mojibake(s)
    if kind == "utf8":
        for wrong in ("latin-1", "cp1252"):
            try:
                t = s.encode(wrong).decode("utf-8")
                if cyr(t) >= 2:
                    return t
            except (UnicodeEncodeError, UnicodeDecodeError):
                pass
    elif kind == "cp1251":
        for wrong in ("cp1252", "latin-1"):
            try:
                return s.encode(wrong).decode("cp1251")
            except (UnicodeEncodeError, UnicodeDecodeError):
                pass
    return s


def safe_name(s: str, limit: int = 150) -> str:
    """A file name from a title: no path separators or characters Windows
    refuses, at most `limit` bytes (names on a NAS cap at 255 bytes, and
    Cyrillic takes two a letter)."""
    s = re.sub(r"[\x00-\x1f/\\]", "_", s).strip().rstrip(". ")
    s = re.sub(r'[<>:"?*|]', "_", s)
    return s.encode("utf-8")[:limit].decode("utf-8", "ignore").strip() or "untitled"
