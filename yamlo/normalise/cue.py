"""Cue sheets: decoding, parsing, which audio file they name."""

import json
import os
import re

import mutagen
from mutagen.flac import FLAC

from ..text import decode_text


def kana(s: str) -> int:
    return sum(1 for c in s if "ぁ" <= c <= "ヿ")


def decode_cue(b: bytes) -> tuple[str, str]:
    """`decode_text`, plus the East Asian code pages it would call CP1251:
    Shift-JIS (CP932) and GBK, both of which Japanese rips use.

    Kanji alone prove nothing: CP1251 lowercase Cyrillic is valid CP932 and
    GBK. Kana are the tell: Japanese text is full of them, and the bytes that
    make them are rare punctuation in CP1251. CP932's half-width katakana are
    what CP1251 capitals turn into, so many of those rule it out."""
    text, enc = decode_text(b)
    if enc != "cp1251":
        return text, enc
    for cand in ("cp932", "gbk"):
        try:
            t = b.decode(cand)
        except UnicodeDecodeError:
            continue
        high = sum(1 for c in t if ord(c) > 127)
        halfwidth = sum(1 for c in t if "｡" <= c <= "ﾟ")
        if high and kana(t) >= 0.15 * high and halfwidth <= 0.1 * high:
            return t, cand
    return text, enc


CUE_CMD = re.compile(r"^\s*(\w+)\s*(.*?)\s*$")


def unquote(v: str) -> str:
    v = v.strip()
    if len(v) >= 2 and v[0] == '"' and v[-1] == '"':
        return v[1:-1]
    m = re.match(r'^"([^"]*)"', v)
    return m.group(1) if m else v


def msf(v: str) -> int:
    m, s, f = (int(x) for x in v.split(":"))
    return (m * 60 + s) * 75 + f  # CD frames, 1/75 s


def parse_cue_text(text: str) -> dict:
    """{album: {...}, files: [{file, tracks: [{n, title, performer, isrc, idx: {0: frames, 1: frames}}]}]}.
    A track belongs to the FILE in force at its INDEX 01 (a gaps-appended
    per-track cue switches FILE between INDEX 00 and 01)."""
    album, files, cur_file, track = {}, [], None, None
    pending = []  # tracks whose INDEX 01 is still to come
    for line in text.splitlines():
        m = CUE_CMD.match(line)
        if not m:
            continue
        cmd, rest = m.group(1).upper(), m.group(2)
        if cmd == "FILE":
            kinds = ("WAVE", "MP3", "AIFF", "BINARY", "FLAC")
            v = rest.rsplit(None, 1)[0] if rest.rstrip().upper().endswith(kinds) else rest
            cur_file = {"file": unquote(v), "tracks": []}
            files.append(cur_file)
        elif cmd == "TRACK":
            parts = rest.split()
            track = {
                "n": int(parts[0]) if parts and parts[0].isdigit() else len(pending) + 1,
                "audio": len(parts) < 2 or parts[1].upper() == "AUDIO",
                "idx": {},
            }
            pending.append(track)
        elif cmd == "INDEX" and track is not None:
            parts = rest.split()
            if len(parts) == 2:
                i = int(parts[0])
                track["idx"][i] = msf(parts[1])
                if i == 1 and cur_file is not None:
                    cur_file["tracks"].append(track)
        elif cmd in ("TITLE", "PERFORMER", "SONGWRITER", "ISRC"):
            (track if track is not None else album)[cmd.lower()] = unquote(rest)
        elif cmd == "CATALOG" and track is None:
            album["catalog"] = rest.strip()
        elif cmd == "REM" and track is None:
            k, _, v = rest.partition(" ")
            album[k.lower()] = unquote(v)
    for f in files:
        f["tracks"] = [t for t in f["tracks"] if t["audio"]]
    return {"album": album, "files": files}


def resolve(ref: str, audio_names) -> tuple[str | None, bool]:
    """(the audio file a cue's FILE names, exact): exact, else by stem (the
    cue was written against the .wav and the image compressed afterwards)."""
    ref = os.path.basename(ref.replace("\\", "/"))
    if ref in audio_names:
        return ref, True
    stem = os.path.splitext(ref)[0].lower()
    for n in sorted(audio_names):
        if os.path.splitext(n)[0].lower() == stem:
            return n, False
        if n.lower().endswith(".iso.wv") and n[:-7].lower() == stem:
            return n, False
    return None, False


def flac_cuesheet(path: str) -> dict | None:
    """A FLAC's native CUESHEET block in parse_cue_text's shape (no titles)."""
    try:
        f = FLAC(path)
    except Exception:  # noqa: BLE001
        return None
    cs = f.cuesheet
    if not cs:
        return None
    tracks = []
    for t in cs.tracks:
        if t.track_number == 170 or t.type != 0:  # lead-out, data
            continue
        idx = {i.index_number: (t.start_offset + i.index_offset) for i in t.indexes}
        if 1 in idx:
            tracks.append({"n": t.track_number, "audio": True, "idx_samples": idx})
    return {"album": {}, "files": [{"file": os.path.basename(path), "tracks": tracks}]} if tracks else None


def embedded_cue_text(path: str) -> str | None:
    """A cue sheet kept in a CUESHEET tag (APEv2 or Vorbis)."""
    try:
        f = mutagen.File(path)
    except Exception:  # noqa: BLE001
        return None
    t = getattr(f, "tags", None)
    if t is None:
        return None
    for k in list(t.keys()):
        if k.lower() == "cuesheet":
            v = t[k]
            if isinstance(v, list):
                v = v[0]
            v = getattr(v, "value", v)
            return v.decode("utf-8", "replace") if isinstance(v, bytes) else str(v)
    return None


def choose_cue(cands: list[dict]) -> dict:
    """Several cues often point at one image (original script, English,
    romaji; one for the .wav, one for the .ape). Prefer: names the file
    exactly; not a transliteration; the original script (more non-ASCII)."""

    def score(c):
        n = c["name"].lower()
        translit = any(w in n for w in ("romaji", "eng", "english", "translit"))
        nonascii = sum(1 for ch in json.dumps(c["parsed"], ensure_ascii=False) if ord(ch) > 127)
        return (c["exact"], not translit, nonascii, -len(n))

    return max(cands, key=score)
