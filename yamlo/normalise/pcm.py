"""PCM in and out: decoding a source to raw samples, encoding a range of
them, and proving an output holds exactly that range."""

import hashlib
import json
import os
import subprocess
import tempfile

from mutagen.flac import FLAC

from ..audio import wv_image
from ..text import alac_empty_tail, ext_of

DEPTHS = (16, 24, 32)  # bits a source may have


def run(cmd: list[str], timeout: int = 3600) -> tuple[int, bytes, str]:
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout)
        return r.returncode, r.stdout, r.stderr.decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        return -1, b"", f"timeout after {timeout}s"


def split_codec(name: str) -> str:
    """A disc image is split into tracks of its own codec where there is an
    encoder: FLAC, WavPack, WAV. The rest become FLAC: APE (no encoder in
    ffmpeg or most distributions), TAK and SHN (none on Linux), TTA (not
    scanned by music servers)."""
    n = name.lower()
    if n.endswith(".wv"):
        return "wv"
    if n.endswith(".wav"):
        return "wav"
    return "flac"


def probe(path: str) -> tuple[int, int, int]:
    """(rate, channels, bits) as ffmpeg will decode it."""
    rc, out, err = run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
                        "stream=sample_rate,channels,bits_per_raw_sample,bits_per_sample,sample_fmt,codec_name",
                        "-of", "json", path], timeout=120)  # fmt: skip
    if rc != 0:
        raise RuntimeError(f"ffprobe: {err.strip()[:300]}")
    s = json.loads(out)["streams"][0]
    bits = int(s.get("bits_per_raw_sample") or 0) or int(s.get("bits_per_sample") or 0)
    if not bits:
        bits = {"s16": 16, "s16p": 16, "s32": 32, "s32p": 32, "u8": 8}.get(s.get("sample_fmt"), 0)
    if s.get("sample_fmt", "").startswith(("flt", "dbl")) and s.get("codec_name", "").startswith("pcm_f"):
        raise RuntimeError("floating-point PCM: not converted")
    return int(s["sample_rate"]), int(s["channels"]), bits


def can_split(path: str) -> bool:
    """Whether a disc image is in a format do_split takes. DSD, floating point
    and most lossy formats are not; an MP3 is cut without decoding."""
    if ext_of(path) == "mp3" or wv_image(path):
        return True
    try:
        return probe(path)[2] in DEPTHS
    except OSError:  # no ffprobe here to ask
        return True
    except (RuntimeError, ValueError, LookupError):
        return False


def md5_range(path: str, start: int, end: int) -> str:
    h = hashlib.md5()
    with open(path, "rb") as fh:
        fh.seek(start)
        left = end - start
        while left > 0:
            b = fh.read(min(left, 8 << 20))
            if not b:
                raise RuntimeError("short read")
            h.update(b)
            left -= len(b)
    return h.hexdigest()


def decode_raw(src: str, dst: str) -> tuple[int, int, int, int, str]:
    """The source's PCM as signed little-endian at its own bit depth, into
    dst. Returns (rate, channels, bits, frames, MD5 of the PCM)."""
    image = wv_image(src)
    if image:
        rate, ch, bits = image.rate, image.channels, image.bits
        rc, _, err = run(["wvunpack", "-q", "-y", "-r", src, "-o", dst])
        if rc != 0:
            raise RuntimeError(f"wvunpack: {err.strip()[:300]}")
        if os.path.getsize(dst) != image.frames * ch * bits // 8:
            raise RuntimeError(f"wvunpack: {os.path.getsize(dst)} bytes for {image.frames} samples")
    else:
        rate, ch, bits = probe(src)
        if bits not in DEPTHS:
            raise RuntimeError(f"{bits}-bit source: not handled")
        fmt = f"s{bits}le"
        cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-xerror", "-i", src,
               "-map", "0:a:0", "-c:a", f"pcm_{fmt}", "-f", fmt, "-y", dst]  # fmt: skip
        rc, _, err = run(cmd)
        if (rc != 0 or err.strip()) and "invalid samples per frame: 0" in err and alac_empty_tail(src):
            # an ALAC that ends on an empty frame: all its audio is before it;
            # decoded again past that one error
            rc, _, err = run([c for c in cmd if c != "-xerror"])
            lines = [ln for ln in err.splitlines() if ln.strip()]
            if (
                rc == 0
                and len(lines) <= 2
                and all("invalid samples per frame: 0" in ln or "Decoding error" in ln for ln in lines)
            ):
                err = ""
        if rc != 0 or err.strip():
            raise RuntimeError(f"ffmpeg decode: {err.strip()[:300] or rc}")
    fb = ch * bits // 8
    size = os.path.getsize(dst)
    if size % fb:
        raise RuntimeError(f"decoded size {size} is not a whole number of {fb}-byte frames")
    return rate, ch, bits, size // fb, md5_range(dst, 0, size)


def encode(raw: str, rate: int, ch: int, bits: int, s0: int, s1: int | None, out: str) -> None:
    """Frames [s0, s1) of the raw PCM into a FLAC."""
    cmd = ["flac", "-s", "-8", "-f", "--force-raw-format", "--endian=little", "--sign=signed",
           f"--channels={ch}", f"--bps={bits}", f"--sample-rate={rate}", f"--skip={s0}", "-o", out, raw]  # fmt: skip
    if s1 is not None:
        cmd[-3:-3] = [f"--until={s1}"]
    rc, _, err = run(cmd)
    if rc != 0:
        raise RuntimeError(f"flac: {err.strip()[:300]}")


def encode_track(codec: str, raw: str, rate: int, ch: int, bits: int, s0: int, s1: int, out: str, work: str) -> None:
    """Frames [s0, s1) of the raw PCM as a FLAC, WavPack or WAV file."""
    if codec == "flac":
        return encode(raw, rate, ch, bits, s0, s1, out)
    fb = ch * bits // 8
    piece = os.path.join(work, "track.raw")
    with open(raw, "rb") as src, open(piece, "wb") as dst:
        src.seek(s0 * fb)
        left = (s1 - s0) * fb
        while left > 0:
            b = src.read(min(left, 8 << 20))
            if not b:
                raise RuntimeError("short read")
            dst.write(b)
            left -= len(b)
    try:
        if codec == "wv":
            # lossless, high mode; --raw-pcm is signed little-endian
            cmd = ["wavpack", "-q", "-y", "-h", f"--raw-pcm={rate},{bits},{ch}", piece, "-o", out]
        else:
            cmd = ["ffmpeg", "-nostdin", "-v", "error", "-f", f"s{bits}le", "-ar", str(rate), "-ac", str(ch),
                   "-i", piece, "-c:a", f"pcm_s{bits}le", "-bitexact", "-y", "-f", "wav", out]  # fmt: skip
        rc, _, err = run(cmd)
        if rc != 0:
            raise RuntimeError(f"{cmd[0]}: {err.strip()[:300]}")
    finally:
        os.unlink(piece)


def check_flac(path: str, want_md5: str, want_frames: int) -> str:
    rc, _, err = run(["flac", "-t", "-s", path])
    if rc != 0:
        raise RuntimeError(f"flac -t {os.path.basename(path)}: {err.strip()[:200]}")
    info = FLAC(path).info
    got = f"{info.md5_signature:032x}"
    if got != want_md5:
        raise RuntimeError(f"{os.path.basename(path)}: MD5 {got} != source range {want_md5}")
    if info.total_samples != want_frames:
        raise RuntimeError(f"{os.path.basename(path)}: {info.total_samples} samples, want {want_frames}")
    return got


def check_track(codec: str, path: str, want_md5: str, want_frames: int, work: str) -> str:
    """flac -t and STREAMINFO for FLAC; for WavPack and WAV, a decode back to
    PCM whose MD5 must be the source range's."""
    if codec == "flac":
        return check_flac(path, want_md5, want_frames)
    back = os.path.join(work, "check.raw")
    try:
        _, _, _, frames, md5 = decode_raw(path, back)
    finally:
        if os.path.exists(back):
            os.unlink(back)
    if (md5, frames) != (want_md5, want_frames):
        raise RuntimeError(
            f"{os.path.basename(path)}: decodes to {frames} frames MD5 {md5}, want {want_frames} / {want_md5}"
        )
    return md5


def range_md5s(path: str, starts: list[int]) -> tuple[int, list[str], str]:
    """(bits, the MD5 of each track's PCM, the same of the first track with
    what lies before it) of a file whose tracks start at these cue frames.
    Decoded as a stream: nothing is written, and little is held."""
    rate, ch, bits = probe(path)
    if bits not in DEPTHS:
        raise RuntimeError(f"{bits}-bit source: not handled")
    if any(s * rate % 75 for s in starts):
        raise RuntimeError(f"{rate} Hz: a cue frame is not a whole sample")
    at = [s * rate // 75 * ch * bits // 8 for s in starts]
    ranges = [(0, at[1] if len(at) > 1 else None), *zip(at, [*at[1:], None], strict=True)]
    sums, pos = [hashlib.md5() for _ in ranges], 0
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-xerror", "-i", path, "-map", "0:a:0",
           "-c:a", f"pcm_s{bits}le", "-f", f"s{bits}le", "-"]  # fmt: skip
    with tempfile.TemporaryFile() as err, subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err) as p:
        while data := p.stdout.read(1 << 20):
            end = pos + len(data)
            for h, (a, b) in zip(sums, ranges, strict=True):
                if a < end and (b is None or b > pos):
                    h.update(data[max(a - pos, 0) : end - pos if b is None else min(b, end) - pos])
            pos = end
        rc = p.wait()
        err.seek(0)
        said = err.read(300).decode("utf-8", "replace").strip()
    if rc != 0 or said:
        raise RuntimeError(f"ffmpeg: {said or rc}")
    if at[-1] >= pos:
        raise RuntimeError("its last track starts after it ends")
    return bits, [h.hexdigest() for h in sums[1:]], sums[0].hexdigest()


def pcm_md5(path: str, work: str) -> str:
    """MD5 of a file's PCM, at its own bit depth (FLAC: its STREAMINFO)."""
    if ext_of(path) == "flac":
        try:
            m = FLAC(path).info.md5_signature
            if m:
                return f"{m:032x}"
        except Exception:  # noqa: BLE001
            pass
    tmp = os.path.join(work, "cmp.raw")
    try:
        return decode_raw(path, tmp)[4]
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def segments(op: dict, rate: int, frames: int) -> list[tuple[dict, int, int]]:
    """[(track, s0, s1)] in samples; the pregap before track 1 joins track 1,
    the last track runs to the end. Sets op["pregap"]."""
    tr = op["entry"]["tracks"]
    starts = []
    for t in tr:
        if "idx_samples" in t:
            starts.append({int(k): v for k, v in t["idx_samples"].items()}[1])
        else:
            num = {int(k): v for k, v in t["idx"].items()}[1] * rate
            if num % 75:
                raise RuntimeError(f"{rate} Hz: cue frame {t['idx'][1]} is not a whole sample")
            starts.append(num // 75)
    op["pregap"] = starts[0]  # samples before track 1's INDEX 01
    starts[0] = 0
    if any(b <= a for a, b in zip(starts, starts[1:], strict=False)) or starts[-1] >= frames:
        raise RuntimeError("cue indexes are not increasing inside the audio")
    ends = starts[1:] + [frames]
    return [(t, a, b) for t, a, b in zip(tr, starts, ends, strict=True)]


def check_length(op: dict, frames: int, rate: int) -> None:
    want = op.get("duration")
    if want:
        got = frames / rate
        if abs(got - want) > 1.0:
            raise RuntimeError(f"decoded {got:.2f}s, header says {want:.2f}s")


MP3_BITRATES = {3: [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320],
                0: [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160]}  # fmt: skip
MP3_RATES = {3: [44100, 48000, 32000], 2: [22050, 24000, 16000], 0: [11025, 12000, 8000]}


def mp3_frames(data: bytes) -> tuple[list[tuple[int, int]], int, int]:
    """The Layer III frames of an MP3 as [(offset, length)], its sample rate
    and samples per frame. ID3v2 at the head and ID3v1/APEv2 at the tail are
    skipped; so is a Xing/Info/VBRI frame, which holds no audio. Anything
    else that is not a frame stops: an image is split only when it parses
    whole."""
    start = 0
    while data[start : start + 3] == b"ID3" and len(data) >= start + 10:
        h = data[start : start + 10]
        start += (
            10 + ((h[6] & 0x7F) << 21 | (h[7] & 0x7F) << 14 | (h[8] & 0x7F) << 7 | (h[9] & 0x7F))
            + (10 if h[5] & 0x10 else 0)
        )  # fmt: skip
    end = len(data)
    if end - start >= 128 and data[end - 128 : end - 125] == b"TAG":
        end -= 128
    if end - start >= 32 and data[end - 32 : end - 24] == b"APETAGEX":
        end -= int.from_bytes(data[end - 20 : end - 16], "little") + (32 if data[end - 9] & 0x80 else 0)
    frames, pos, rate, spf = [], start, None, None
    while pos + 4 <= end:
        b1, b2, b3 = data[pos + 1], data[pos + 2], data[pos + 3]
        ver, layer, bri, sri = (b1 >> 3) & 3, (b1 >> 1) & 3, b2 >> 4, (b2 >> 2) & 3
        if data[pos] != 0xFF or (b1 & 0xE0) != 0xE0 or ver == 1 or layer != 1 or bri in (0, 15) or sri == 3:
            raise RuntimeError(f"no MPEG Layer III frame at byte {pos} of {end}")
        r = MP3_RATES[ver][sri]
        br = MP3_BITRATES[3 if ver == 3 else 0][bri] * 1000
        length = (144 if ver == 3 else 72) * br // r + ((b2 >> 1) & 1)
        if rate is None:
            rate, spf = r, (1152 if ver == 3 else 576)
            side = (17 if b3 >> 6 == 3 else 32) if ver == 3 else (9 if b3 >> 6 == 3 else 17)
            if data[pos + 4 + side : pos + 8 + side] in (b"Xing", b"Info") or data[pos + 36 : pos + 40] == b"VBRI":
                pos += length
                continue
        elif r != rate:
            raise RuntimeError(f"sample rate changes at byte {pos}")
        if pos + length > end:
            raise RuntimeError(f"last frame cut short at byte {pos}")
        frames.append((pos, length))
        pos += length
    if not frames:
        raise RuntimeError("no MPEG audio frames")
    return frames, rate, spf
