"""Decode every audio file under a folder, before anything is changed there.

Each file is read (mutagen, else ffprobe) and then decoded in full: `flac -t`
for FLAC, wvunpack for a WavPack behind a disc image (audio.wv_image), ffmpeg
to nowhere for the rest. A file that fails either gets a
verdict from the decode rules (audio.decode_verdict): "stop", or
"ignored: <why>". decode.tsv lists every such file; nothing is written
beside the audio.
"""

import concurrent.futures as cf
import csv
import json
import os
from dataclasses import dataclass

import mutagen

from .audio import decode_verdict, wv_image
from .text import AUDIO_EXTS, SKIP_DIRS, ext_of, junk_name, run

CODEC_BY_CLASS = {"MP3": "mp3", "FLAC": "flac", "MonkeysAudio": "ape", "WavPack": "wavpack",
                  "TrueAudio": "tta", "TAK": "tak", "OptimFROG": "optimfrog", "WAVE": "pcm", "AIFF": "pcm",
                  "OggVorbis": "vorbis", "OggOpus": "opus", "OggFLAC": "flac", "ASF": "wma",
                  "DSF": "dsd", "DSDIFF": "dsd", "Musepack": "musepack", "AAC": "aac", "AC3": "ac3"}  # fmt: skip


@dataclass
class Result:
    path: str
    size: int
    codec: str = ""
    error: str | None = None  # could not be read at all
    ok: bool | None = None  # the full decode; None when not decoded
    decode_error: str | None = None


def files_under(root: str, leave_out: set[str] = frozenset()) -> list[str]:
    out = []
    for dp, dns, fns in os.walk(root):
        dns[:] = sorted(d for d in dns if d not in SKIP_DIRS and not junk_name(d))
        out += [os.path.join(dp, n) for n in sorted(fns) if ext_of(n) in AUDIO_EXTS and not junk_name(n)]
    return [p for p in out if p not in leave_out]


def _codec_mutagen(path: str) -> str | None:
    return codec_of(mutagen.File(path))


def codec_of(f) -> str | None:
    if f is None:
        return None
    cls = type(f).__name__
    if cls in ("MP4", "EasyMP4"):
        c = (getattr(f.info, "codec", "") or "").lower()
        return "alac" if c.startswith("alac") else ("aac" if c.startswith("mp4a") else c)
    if cls == "ASF":
        return "wma-lossless" if "lossless" in (getattr(f.info, "codec_name", "") or "").lower() else "wma"
    if not getattr(f.info, "length", 0):
        return ""  # tags recognised, the stream not (a bare APEv2 file): ffprobe says
    return CODEC_BY_CLASS.get(cls, cls.lower())


def _codec_ffprobe(path: str) -> str:
    rc, out, err = run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", path], timeout=60)
    if rc != 0:
        raise RuntimeError(f"ffprobe: {err.strip()[:300] or rc}")
    a = next((s for s in json.loads(out or "{}").get("streams", []) if s.get("codec_type") == "audio"), None)
    if not a:
        raise RuntimeError("no audio stream")
    c = a.get("codec_name", "")
    return "pcm" if c.startswith("pcm_") else c


def probe(path: str) -> Result:
    size = os.path.getsize(path)
    r = Result(path, size)
    if size == 0:
        r.error = "empty file"
        return r
    if wv_image(path):
        r.codec = "wavpack"
        return r
    why = ""
    try:
        codec = _codec_mutagen(path)
    except Exception as e:  # noqa: BLE001 -- any parser failure is a finding
        codec, why = None, f"mutagen: {type(e).__name__}: {e}"[:300]
    if not codec:
        try:
            codec = _codec_ffprobe(path)
        except Exception as e:  # noqa: BLE001
            if codec is None:
                r.error = "; ".join(x for x in (why, str(e)[:300]) if x) or "unreadable"
                return r
    r.codec = codec or ""
    return r


def decode_one(r: Result) -> Result:
    if r.error:
        return r
    if r.codec == "flac":
        rc, _, err = run(["flac", "-t", "-s", r.path], timeout=1800)
    elif wv_image(r.path):
        rc, _, err = run(["wvunpack", "-q", "-v", r.path], timeout=1800)
    else:
        rc, _, err = run(["ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-i", r.path,
                          "-map", "0:a:0", "-f", "null", "-"], timeout=1800)  # fmt: skip
    lines = [ln for ln in err.splitlines() if ln.strip()]
    # flac -t exits 0 on a clean decode and still warns about an MD5 the
    # encoder never wrote: a note, not a failure
    r.ok = rc == 0 if r.codec == "flac" else (rc == 0 and not lines)
    r.decode_error = "\n".join(lines[:3])[:500] if lines or rc else None
    return r


def check(path: str) -> Result:
    return decode_one(probe(path))


def decode(root: str, out_tsv: str, workers: int = 4, leave_out: set[str] = frozenset()):
    """Every audio file under root, decoded. Writes decode.tsv (path, size,
    codec, verdict, error) for the files that failed; returns (files,
    bytes, rows, stops)."""
    paths = files_under(root, leave_out)
    with cf.ThreadPoolExecutor(workers) as ex:
        results = list(ex.map(check, paths))
    rows, stops = [], []
    for r in results:
        if r.error is None and r.ok:
            continue
        verdict = decode_verdict(r.path, r.size, r.codec, r.error)
        if verdict == "stop":
            stops.append(r.path)
        why = " ".join((r.error or r.decode_error or "exit != 0").split())[:300]
        rows.append([r.path, r.size, r.codec, verdict, why])
    rows.sort()
    write_rows(out_tsv, rows)
    return len(results), sum(r.size for r in results), rows, stops


def write_rows(out_tsv: str, rows: list[list]) -> None:
    os.makedirs(os.path.dirname(out_tsv) or ".", exist_ok=True)
    with open(out_tsv, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, delimiter="\t")
        w.writerow(["path", "size", "codec", "verdict", "error"])
        w.writerows(rows)
