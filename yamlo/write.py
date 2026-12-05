"""Every change to an audio file's tags goes through `guarded()`.

What it guarantees, or refuses with `WriteRefused`:
- a file with another hard link is never written: the other name may be a
  seeding torrent's data, which a tag write would corrupt ("hard-linked");
- the audio does not change: its hash (tags excluded) is taken before and
  after, and the file is put back from a copy when it differs
  ("audio-hash-changed");
- an MP3 that had a LAME/Xing info frame (encoder delay and padding, for
  gapless playback) still has it ("lame-header-lost"): a remux drops it;
- the file's mtime, and its folder's, move to now, so a music server's
  scanner, which skips files whose mtime did not change, sees the edit.

Each write is reported to an optional `log` callback as one event.

The one exception: the Lidarr intake's deferred write (yamlo.intake), which
writes through beets' `try_write` once no file under the downloads folder
shares the file's inode (the torrent is gone; the link to Lidarr's media
folder remains, so the link-count rule here would never let it through).
"""

import os
import shutil
from collections.abc import Callable
from datetime import UTC, datetime

from .audio import audio_hash, mp3_span
from .text import ext_of

# APEv2 keys WavPack files carry for the Vorbis-style names
APE_KEYS = {"ALBUMARTIST": "Album Artist", "DATE": "Year", "TRACKNUMBER": "Track", "DISCNUMBER": "Disc"}


class WriteRefused(Exception):
    """A write that would break a rule; the message is the rule's name."""


def has_lame_header(path: str) -> bool:
    """True when the first MPEG frame is a Xing/Info frame (the LAME tag
    lives in it): it carries the encoder delay and padding."""
    with open(path, "rb") as fh:
        start, end = mp3_span(fh, os.path.getsize(path))
        fh.seek(start)
        head = fh.read(min(4096, max(0, end - start)))
    return b"Xing" in head or b"Info" in head


def _backup_name(path: str) -> str:
    # hidden and without a media extension: a scanner watching the folder
    # must not take the copy for a track
    d, n = os.path.split(path)
    return os.path.join(d, f".{n}.yamlo-bak")


def guarded(path: str, change: Callable[[str], None], log: Callable[[dict], None] | None = None) -> dict:
    """Run `change(path)`, which edits the file's tags in place, under the
    rules above. Returns the event it logged."""
    st = os.stat(path)
    if st.st_nlink > 1:
        raise WriteRefused("hard-linked")
    mp3 = ext_of(path) in ("mp3", "mp2")
    before = audio_hash(path)
    lame_before = mp3 and has_lame_header(path)
    backup = _backup_name(path)
    shutil.copy2(path, backup)
    try:
        try:
            change(path)
            after = audio_hash(path)
        except BaseException:
            # the change failed part of the way (a write error, an interrupt):
            # the file may be half written, so the copy taken before goes back
            os.replace(backup, path)
            raise
        broken = None
        if after != before:
            broken = "audio-hash-changed"
        elif lame_before and not has_lame_header(path):
            broken = "lame-header-lost"
        if broken:
            os.replace(backup, path)
            raise WriteRefused(broken)
        os.utime(path, None)
        os.utime(os.path.dirname(path) or ".", None)
    finally:
        if os.path.exists(backup):
            os.remove(backup)
    event = {"time": datetime.now(UTC).isoformat(timespec="seconds"), "op": "tags", "path": path,
             "hash": f"{after[0]}:{after[1]}"}  # fmt: skip
    if log:
        log(event)
    return event


def set_tags(path: str, tags: dict[str, list[str]], codec: str | None = None) -> None:
    """Write Vorbis-style tags (TITLE, ARTIST, TRACKNUMBER, ...) into a FLAC
    (replacing what it had), a WavPack (APEv2), an MP3 or a WAV (ID3v2), in
    place. Use through `write_tags`, which guards it."""
    codec = codec or ext_of(path)
    tags = {k: [x for x in v if x not in (None, "")] for k, v in tags.items()}
    tags = {k: v for k, v in tags.items() if v}
    if codec == "flac":
        from mutagen.flac import FLAC

        f = FLAC(path)
        f.delete()
        for k, v in tags.items():
            f[k] = v
        f.save()
        return
    for n, t in (("TRACKNUMBER", "TRACKTOTAL"), ("DISCNUMBER", "DISCTOTAL")):
        if n in tags and t in tags:
            tags[n] = [f"{tags[n][0]}/{tags.pop(t)[0]}"]
        tags.pop(t, None)
    if codec == "wv":
        from mutagen.wavpack import WavPack

        f = WavPack(path)
        if f.tags is None:
            f.add_tags()
        for k, v in tags.items():
            f.tags[APE_KEYS.get(k, k.title())] = v
        f.save()
        return
    # WAV (an ID3v2 chunk, which TagLib and mediafile both read) or MP3
    from mutagen import id3
    from mutagen.mp3 import MP3
    from mutagen.wave import WAVE

    frames = {"TITLE": id3.TIT2, "ARTIST": id3.TPE1, "ALBUM": id3.TALB, "ALBUMARTIST": id3.TPE2,
              "TRACKNUMBER": id3.TRCK, "DISCNUMBER": id3.TPOS, "DATE": id3.TDRC, "GENRE": id3.TCON,
              "COMPOSER": id3.TCOM, "ISRC": id3.TSRC}  # fmt: skip
    f = MP3(path) if codec in ("mp3", "mp2") else WAVE(path)
    if f.tags is None:
        f.add_tags()
    for k, v in tags.items():
        if k in frames:
            f.tags.add(frames[k](encoding=3, text=v))
        else:
            f.tags.add(id3.TXXX(encoding=3, desc=k, text=v))
    f.save()


def write_tags(path: str, tags: dict[str, list[str]], codec: str | None = None, log=None) -> dict:
    """`set_tags` under `guarded`."""
    return guarded(path, lambda p: set_tags(p, tags, codec), log)
