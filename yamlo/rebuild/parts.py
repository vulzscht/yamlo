"""A file as its audio and what is around it, and the key of its audio.

The key names the audio alone, so a file is known again under any name and
with any tags:

  pcm:<md5>    lossless audio but ALAC: the MD5 of its samples at their own
               depth (a FLAC says it in its header; the rest are decoded)
  mpeg:<md5>   MP3 and MP2: their frames
  mdat:<md5>   MP4, ALAC in it too: its media data
  bytes:<md5>  anything else: the file without its tags
"""

import base64
import hashlib
import io
import os
import subprocess

from ..audio import md5_span, mp3_span, mp4_mdat, wv_image
from ..text import ext_of

ASF = bytes.fromhex("3026b2758e66cf11a6d900aa0062ce6c")
DECODED = {"wv", "ape", "wav", "tta", "tak", "aif", "aiff", "shn", "ofr"}  # lossless, but its header has no hash
STREAMINFO, SEEKTABLE = 0, 3
BLOB_MIN = 4096  # a longer piece than this is kept once, by its hash


def id3_size(data: bytes) -> int:
    """How long the ID3 tags in front are."""
    return mp3_span(io.BytesIO(data), len(data))[0]


def flac_blocks(data: bytes, start: int = 0) -> tuple[list[tuple[int, bytes]], int]:
    """A FLAC's metadata blocks as [(type, body)], and where its frames begin."""
    if data[start : start + 4] != b"fLaC":
        raise ValueError("not a FLAC")
    out, pos, last = [], start + 4, False
    while not last:
        if pos + 4 > len(data):
            raise EOFError
        last, kind, size = bool(data[pos] & 0x80), data[pos] & 0x7F, int.from_bytes(data[pos + 1 : pos + 4], "big")
        if pos + 4 + size > len(data):
            raise EOFError
        out.append((kind, data[pos + 4 : pos + 4 + size]))
        pos += 4 + size
    return out, pos


def flac_head(path: str) -> tuple[int, list[tuple[int, bytes]], int]:
    """(where "fLaC" is, the blocks, where the frames begin)."""
    size, n = os.path.getsize(path), 1 << 16
    with open(path, "rb") as fh:
        start = mp3_span(fh, size)[0]
        while True:
            fh.seek(0)
            data = fh.read(start + n)
            try:
                blocks, pos = flac_blocks(data, start)
                return start, blocks, pos
            except EOFError:
                if len(data) >= size:
                    raise ValueError("a FLAC cut short") from None
                n *= 8


def streaminfo(body: bytes) -> dict:
    """rate, channels, bits, samples, md5 of a STREAMINFO block."""
    v = int.from_bytes(body[10:18], "big")
    return {"rate": v >> 44, "channels": (v >> 41 & 7) + 1, "bits": (v >> 36 & 31) + 1, "samples": v & (1 << 36) - 1,
            "md5": body[18:34].hex()}  # fmt: skip


def flac_info(path: str) -> dict:
    return streaminfo(flac_head(path)[1][0][1])


def flac_join(blocks: list[tuple[int, bytes]]) -> bytes:
    out = b"fLaC"
    for n, (kind, body) in enumerate(blocks, 1):
        out += bytes([kind | (0x80 if n == len(blocks) else 0)]) + len(body).to_bytes(3, "big") + body
    return out


def _wav_data(fh, size: int) -> tuple[int, int]:
    fh.seek(0)
    if fh.read(4) != b"RIFF":
        raise ValueError("not a RIFF")
    pos = 12
    while pos + 8 <= size:
        fh.seek(pos)
        head = fh.read(8)
        n = int.from_bytes(head[4:8], "little")
        if head[:4] == b"data":
            return pos + 8, min(size, pos + 8 + n)
        pos += 8 + n + (n & 1)
    raise ValueError("no data chunk")


def span(path: str) -> tuple[int, int]:
    """(start, end) of a file's audio; the whole file when it is not known
    where its tags are."""
    ext, size = ext_of(path), os.path.getsize(path)
    try:
        if ext == "flac":
            start = flac_head(path)[2]
            with open(path, "rb") as fh:
                return start, max(start, mp3_span(fh, size)[1])
        with open(path, "rb") as fh:
            if ext in ("m4a", "m4b", "mp4", "alac"):
                return mp4_mdat(fh, size)
            if ext == "wav":
                return _wav_data(fh, size)
            if ext == "wma":
                head = fh.read(24)
                return (int.from_bytes(head[16:24], "little"), size) if head[:16] == ASF else (0, size)
            if ext in ("mp3", "mp2", "wv", "ape", "tta", "tak", "mpc", "ofr"):
                return mp3_span(fh, size)
    except (ValueError, OSError, IndexError):
        pass
    return 0, size


def pcm_md5(path: str) -> str:
    """The MD5 of a file's samples at their own depth, decoded as a stream."""
    from ..normalise.pcm import probe

    if wv_image(path):
        cmd = ["wvunpack", "-q", "-r", path, "-o", "-"]
    else:
        fmt = f"s{probe(path)[2]}le"
        cmd = ["ffmpeg", "-nostdin", "-v", "error", "-i", path, "-map", "0:a:0", "-c:a", f"pcm_{fmt}", "-f", fmt, "-"]
    h = hashlib.md5()
    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    while b := p.stdout.read(8 << 20):
        h.update(b)
    if p.wait() != 0:
        raise ValueError(f"does not decode: {os.path.basename(path)}")
    return h.hexdigest()


def key(path: str) -> str:
    ext = ext_of(path)
    if ext == "flac":
        info = flac_info(path)
        if int(info["md5"], 16):
            return "pcm:" + info["md5"]
        return "pcm:" + pcm_md5(path)
    if ext in DECODED:
        try:
            return "pcm:" + pcm_md5(path)
        except (ValueError, RuntimeError, OSError):
            pass  # floating point, or damaged: by its bytes
    start, end = span(path)
    with open(path, "rb") as fh:
        got = md5_span(fh, start, end)
    if ext in ("mp3", "mp2"):
        return "mpeg:" + got
    return ("mdat:" if ext in ("m4a", "m4b", "mp4", "alac") else "bytes:") + got


# --- bytes around the audio, with each picture kept once ------------------------------


def pack(data: bytes, pictures: list[bytes], keep) -> list:
    """The bytes as pieces: base64 text, or {"blob": sha256} for each picture
    in them and each other long piece. `keep(bytes) -> sha256` stores one."""
    cuts = []
    for pic in sorted(set(pictures), key=len, reverse=True):
        at = data.find(pic) if len(pic) > BLOB_MIN else -1
        while at >= 0:
            if all(at + len(pic) <= a or at >= b for a, b in cuts):
                cuts.append((at, at + len(pic)))
            at = data.find(pic, at + len(pic))
    out, pos = [], 0
    for a, b in [*sorted(cuts), (len(data), len(data))]:
        for piece, picture in ((data[pos:a], False), (data[a:b], True)):
            if picture and piece or len(piece) > BLOB_MIN and piece.strip(b"\0"):
                out.append({"blob": keep(piece)})
            elif len(piece) > BLOB_MIN:
                out.append({"zeros": len(piece)})
            elif piece:
                out.append(base64.b64encode(piece).decode())
        pos = b
    return out


def unpack(pieces: list, blob) -> bytes:
    """The bytes again; `blob(sha256) -> bytes`."""
    return b"".join(base64.b64decode(p) if isinstance(p, str) else blob(p["blob"]) if "blob" in p
                    else bytes(p["zeros"]) for p in pieces)  # fmt: skip


def pictures(path: str) -> list[bytes]:
    """The pictures in a file's tags."""
    import mutagen.id3

    try:
        f = mutagen.File(path)
    except Exception:  # noqa: BLE001 -- its bytes are kept whole then
        return []
    out = [p.data for p in getattr(f, "pictures", None) or []]
    tags = getattr(f, "tags", None)
    if ext_of(path) == "flac":
        try:
            tags = mutagen.id3.ID3(path)  # one in front of the FLAC
        except (mutagen.MutagenError, OSError):
            return out
    if tags is None:
        return out
    if hasattr(tags, "getall"):
        out += [a.data for a in tags.getall("APIC")]
    for name in ("covr", "Cover Art (Front)", "WM/Picture"):
        try:
            v = tags[name]
        except (KeyError, ValueError, TypeError):
            continue
        out += [bytes(getattr(x, "value", x)) for x in (v if isinstance(v, list) else [v])]
    return out
