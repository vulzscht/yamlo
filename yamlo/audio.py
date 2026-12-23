"""The audio of a file, apart from its tags: a hash that tag edits never
change, and whether the audio decodes.

The hash, by container:
  flac       the STREAMINFO MD5 of the PCM (written by the encoder; tag
             edits never touch it, and `flac -t` proves the audio matches it)
  mp3, mp2   MD5 of the bytes between the ID3v2 tag and the trailing tags
             (ID3v1, APEv2, Lyrics3): the MPEG frames themselves, the
             Xing/LAME info frame included
  m4a/mp4    MD5 of the mdat payload
  else       MD5 of ffmpeg's decoded PCM (wvunpack's for a WavPack behind a
             disc image, see wv_image)

The decode rules decide what a file that fails a full decode gets: "stop"
(a person looks at it), or "ignored: <why>" for damage that is only in the
tags, an empty or tags-only file, an ALAC's empty last frame, or a lossy
file with at most five bad frames (an old rip's audible click is not worth
stopping a whole artist for).
"""

import hashlib
import os
import struct
import subprocess
import threading
from typing import NamedTuple

from mutagen.flac import FLAC
from mutagen.wavpack import WavPackInfo

from .text import LOSSLESS_CODECS, alac_empty_tail, ext_of

MAX_BAD_FRAMES = 5
WV_SEARCH = 1 << 20  # how far wvunpack itself looks for the first block


def md5_span(fh, start: int, end: int) -> str:
    h = hashlib.md5()
    fh.seek(start)
    left = end - start
    while left > 0:
        b = fh.read(min(left, 8 << 20))
        if not b:
            break
        h.update(b)
        left -= len(b)
    return h.hexdigest()


def mp3_span(fh, size: int) -> tuple[int, int]:
    """(start, end) of the audio between an ID3v2 head and ID3v1, APEv2 and
    Lyrics3 tails. Works for a FLAC with an ID3 tag in front, too."""
    fh.seek(0)
    head = fh.read(10)
    start = 0
    while head[:3] == b"ID3" and len(head) == 10:
        sz = (head[6] & 0x7F) << 21 | (head[7] & 0x7F) << 14 | (head[8] & 0x7F) << 7 | (head[9] & 0x7F)
        start += 10 + sz + (10 if head[5] & 0x10 else 0)
        fh.seek(start)
        head = fh.read(10)
    end = size
    while end - start > 128:
        fh.seek(end - 128)
        if fh.read(3) == b"TAG":
            end -= 128
            continue
        fh.seek(end - 32)
        footer = fh.read(32)
        if footer[:8] == b"APETAGEX":
            tsize = struct.unpack("<I", footer[12:16])[0]
            flags = struct.unpack("<I", footer[20:24])[0]
            end -= tsize + (32 if flags & 0x80000000 else 0)
            continue
        fh.seek(end - 15)
        tail = fh.read(15)
        if tail[6:] == b"LYRICS200":
            end -= int(tail[:6]) + 15
            continue
        break
    return start, end


def mp4_mdat(fh, size: int) -> tuple[int, int]:
    pos = 0
    while pos + 8 <= size:
        fh.seek(pos)
        hdr = fh.read(16)
        sz, typ = struct.unpack(">I4s", hdr[:8])
        hl = 8
        if sz == 1:
            sz, hl = struct.unpack(">Q", hdr[8:16])[0], 16
        elif sz == 0:
            sz = size - pos
        if typ == b"mdat":
            return pos + hl, pos + sz
        if sz < 8:
            break
        pos += sz
    raise ValueError("no mdat")


def tags_only(path: str) -> bool:
    """True for a file with no audio between its tags: a 128-byte ID3v1
    placeholder (a #dummy.mp3)."""
    size = os.path.getsize(path)
    with open(path, "rb") as fh:
        start, end = mp3_span(fh, size)
        fh.seek(start)
        rest = fh.read(129)
    return end <= start or (len(rest) == 128 and rest[:3] == b"TAG")


class WvImage(NamedTuple):
    offset: int  # of the first WavPack block
    rate: int
    channels: int
    bits: int
    frames: int

    @property
    def seconds(self) -> float:
        return self.frames / self.rate


def wv_image(path: str) -> WvImage | None:
    """The audio of an .iso.wv: an ISO 9660 disc image, with scans and a cue
    in it, whose WavPack begins within its first MiB. wvunpack skips to the
    audio; ffmpeg and mutagen do not. None for any other file, a plain
    WavPack included. The name does not tell: some are only called .wv."""
    if ext_of(path) != "wv":
        return None
    try:
        with open(path, "rb") as fh:
            head = fh.read(WV_SEARCH)
            if head.startswith(b"wvpk"):
                return None
            i = head.find(b"wvpk")
            while i >= 0:
                h = head[i : i + 32]
                fh.seek(i + 8 + int.from_bytes(h[4:8], "little"))
                version = int.from_bytes(h[8:10], "little")
                # a real block: a known version, and the next one where its length says
                if len(h) == 32 and 0x402 <= version <= 0x410 and fh.read(4) == b"wvpk":
                    flags = int.from_bytes(h[24:28], "little")
                    fh.seek(i)
                    info = WavPackInfo(fh)
                    if flags & 0x80 or info.bits_per_sample not in (16, 24, 32):
                        return None  # floating point, DSD: not handled
                    frames = round(info.length * info.sample_rate)
                    return WvImage(i, info.sample_rate, int(info.channels), info.bits_per_sample, frames)
                i = head.find(b"wvpk", i + 1)
    except Exception:  # noqa: BLE001 -- not readable as one: the caller's decoder says what it is
        return None
    return None


def wv_pcm_md5(path: str) -> tuple[str, str]:
    """(MD5 of the PCM as wvunpack decodes it, "") or ("", its complaint)."""
    h = hashlib.md5()
    p = subprocess.Popen(["wvunpack", "-q", "-r", path, "-o", "-"], stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)  # fmt: skip
    err = []
    t = threading.Thread(target=lambda: err.append(p.stderr.read()), daemon=True)
    t.start()
    while b := p.stdout.read(8 << 20):
        h.update(b)
    rc = p.wait(timeout=1800)
    t.join()
    if rc != 0:
        return "", " ".join(err[0].decode("utf-8", "replace").split())[:200] or f"wvunpack: {rc}"
    return h.hexdigest(), ""


def decodes_without_tags(path: str) -> bool:
    """Decode a FLAC or MP3 with its ID3v2 head and ID3v1/APEv2/Lyrics3 tail
    cut off, streamed to the decoder; the file is not changed. An ID3 tag in
    front of a FLAC, or a broken ID3 frame (a bad BOM), fails the plain
    decode and not this one. For FLAC a pass also checks the STREAMINFO MD5:
    the audio is bit-exact."""
    ext = ext_of(path)
    with open(path, "rb") as fh:
        start, end = mp3_span(fh, os.path.getsize(path))
        if ext == "flac":
            fh.seek(start)
            i = fh.read(1 << 20).find(b"fLaC")
            if i < 0:
                return False
            start += i
    if end <= start:
        return False
    if ext == "flac":
        cmd = ["flac", "-t", "-s", "-"]
    elif ext == "mp3":
        cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-f", "mp3", "-i", "pipe:0",
               "-map", "0:a:0", "-f", "null", "-"]  # fmt: skip
    else:
        return False
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

    def feed() -> None:
        try:
            with open(path, "rb") as fh:
                fh.seek(start)
                left = end - start
                while left > 0:
                    b = fh.read(min(left, 8 << 20))
                    if not b:
                        break
                    p.stdin.write(b)
                    left -= len(b)
        except BrokenPipeError:
            pass
        finally:
            try:
                p.stdin.close()
            except BrokenPipeError:
                pass

    t = threading.Thread(target=feed, daemon=True)
    t.start()
    err = p.stderr.read()
    rc = p.wait(timeout=1800)
    t.join()
    return rc == 0 and (ext == "flac" or not err.strip())


def pcm_md5(path: str) -> str | None:
    if wv_image(path):
        return wv_pcm_md5(path)[0] or None
    r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", path, "-map", "0:a:0", "-f", "md5", "-"],
                       capture_output=True, timeout=1800)  # fmt: skip
    out = r.stdout.decode().strip()
    return out[4:] if r.returncode == 0 and out.startswith("MD5=") else None


def audio_hash(path: str) -> tuple[str, str]:
    """(kind, hash) of the audio alone; ("empty", "") for a 0-byte file and
    ("error", <first words of the decoder's complaint>) when nothing reads it."""
    ext = ext_of(path)
    size = os.path.getsize(path)
    if size == 0:
        return "empty", ""
    try:
        if ext == "flac":
            m = FLAC(path).info.md5_signature
            if m:
                return "flac-md5", f"{m:032x}"
        if ext in ("mp3", "mp2"):
            with open(path, "rb") as fh:
                a, b = mp3_span(fh, size)
                return "mpeg-frames", md5_span(fh, a, b)
        if ext in ("m4a", "mp4", "m4b", "alac"):
            with open(path, "rb") as fh:
                a, b = mp4_mdat(fh, size)
                return "mdat", md5_span(fh, a, b)
    except Exception:  # noqa: BLE001 -- fall through to a decode
        pass
    if wv_image(path):
        got, why = wv_pcm_md5(path)
        return ("pcm-md5", got) if got else ("error", why)
    r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", path, "-map", "0:a:0", "-f", "md5", "-"],
                       capture_output=True, timeout=1800)  # fmt: skip
    out = r.stdout.decode().strip()
    if r.returncode != 0 or not out.startswith("MD5="):
        return "error", " ".join(r.stderr.decode("utf-8", "replace").split())[:200]
    return "pcm-md5", out[4:]


def m4a_codec(path: str) -> str:
    """The audio codec of an .m4a; "" when ffprobe cannot read it (no moov)."""
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=codec_name",
                        "-of", "csv=p=0", path], capture_output=True, timeout=120)  # fmt: skip
    return r.stdout.decode().strip()


def is_alac(path: str) -> bool:
    return m4a_codec(path) == "alac"


def flac_ok(path: str) -> bool:
    """`flac -t`: the file decodes and its audio matches its STREAMINFO MD5."""
    r = subprocess.run(["flac", "-t", "-s", path], capture_output=True, timeout=1800)
    return r.returncode == 0


def flac_short(path: str) -> int:
    """How many samples a FLAC ends short of what its header says, when that
    is all there is to say against it: no MD5 in the header (the encoder never
    finished it), every frame decodes, and less than one frame is missing, so
    none was lost on the way. 0 for any other file."""
    try:
        info = FLAC(path).info
    except Exception:  # noqa: BLE001 -- not a FLAC mutagen reads
        return 0
    if info.md5_signature or not info.total_samples or info.bits_per_sample not in (16, 24):
        return 0
    r = subprocess.run(["flac", "-t", "-s", path], capture_output=True, timeout=1800)
    lines = [ln for ln in r.stderr.decode("utf-8", "replace").splitlines() if ln.strip()]
    if r.returncode == 0 or len(lines) != 1 or "number of samples is smaller than" not in lines[0]:
        return 0
    fmt, width = ("s16le", 2) if info.bits_per_sample == 16 else ("s24le", 3)
    p = subprocess.Popen(["ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-i", path, "-map", "0:a:0",
                          "-f", fmt, "-"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)  # fmt: skip
    said: list[bytes] = []
    t = threading.Thread(target=lambda: said.append(p.stderr.read()), daemon=True)
    t.start()
    n = 0
    while b := p.stdout.read(1 << 20):
        n += len(b)
    rc = p.wait(timeout=1800)
    t.join()
    missing = info.total_samples - n // (width * info.channels)
    return missing if rc == 0 and not b"".join(said).strip() and 0 < missing < info.max_blocksize else 0


def flac_sound(path: str) -> bool:
    """A FLAC whose audio is whole, by the rules the decode goes by."""
    return flac_ok(path) or decodes_without_tags(path) or flac_short(path) > 0


def bad_packets(path: str) -> tuple[int, list[str]]:
    """How many packets ffmpeg fails to decode, and its error lines: one per
    bad frame ("Error submitting packet to decoder", "Decoding error");
    without those, any error line counts as one. A file that does not decode
    to its end counts 1000 more."""
    r = subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-i", path, "-map", "0:a:0",
                        "-f", "null", "-"], capture_output=True, timeout=1800)  # fmt: skip
    lines = [ln for ln in r.stderr.decode("utf-8", "replace").splitlines() if ln.strip()]
    if r.returncode != 0:
        return len(lines) + 1000, lines
    # an ID3 frame ffmpeg cannot read is a tag, not a frame of audio
    audio = [ln for ln in lines if not any(t in ln for t in ("BOM value", "Error reading frame",
                                                                "Error reading comment frame"))]  # fmt: skip
    packets = sum("Error submitting packet" in ln or "Decoding error" in ln for ln in audio)
    return packets or len(audio), lines


def decode_verdict(path: str, size: int, codec: str, scan_err: str | None) -> str:
    """What a file that failed a full decode gets: "stop", or "ignored: <why>",
    however many files of an album have it."""
    if scan_err == "empty file":
        return "ignored: empty file"
    if tags_only(path):
        return "ignored: tags only, no audio"
    if scan_err:
        return "stop"
    if ext_of(path) in ("flac", "mp3") and decodes_without_tags(path):
        return "ignored: bad tags, audio clean without them"
    if ext_of(path) == "flac" and (short := flac_short(path)):
        return f"ignored: ends {short} samples early, less than one frame"
    if codec in LOSSLESS_CODECS and codec != "alac":
        return "stop"
    n, lines = bad_packets(path)
    if codec == "alac":
        if n == 1 and "invalid samples per frame: 0" in "\n".join(lines) and alac_empty_tail(path):
            return "ignored: empty last ALAC frame"
        return "stop"
    if n == 0:
        return "ignored: bad tags, audio decodes to the end"
    return f"ignored: {n} bad frame{'s' if n > 1 else ''}" if n <= MAX_BAD_FRAMES else "stop"
