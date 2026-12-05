"""A track's spectrogram, for a person to check the comparison by eye.

ffmpeg's `showspectrumpic` draws the whole track (time left to right,
frequency bottom to top, linear, 0 Hz to Nyquist); Pillow adds a kHz scale
on the left, a title, and, where the comparison found a brick-wall low-pass
in that track, a red line at its frequency. A lossy source shows as a flat
edge across the whole track (16 kHz for many MP3s, 19-20 kHz for high
bitrates); a CD rip reaches 20-22 kHz, fading with the music.

Images are cached by the file's path, size and mtime (and the line), in a
folder that may be thrown away (the pod's /tmp): a track nobody opens costs
nothing.
"""

import hashlib
import io
import os
import subprocess
import tempfile

W, H = 1024, 384
LEFT, TOP = 52, 24


def cache_dir() -> str:
    d = os.path.join(tempfile.gettempdir(), "yamlo-spectra")
    os.makedirs(d, exist_ok=True)
    return d


def key(path: str, cutoff: float | None, title: str) -> str:
    st = os.stat(path)
    raw = f"{path}\0{st.st_size}\0{st.st_mtime_ns}\0{cutoff}\0{title}\0{W}x{H}"
    return hashlib.sha1(raw.encode("utf-8", "surrogateescape")).hexdigest()


def draw(path: str, rate: int) -> bytes:
    """The bare spectrogram as PNG bytes, W x H."""
    p = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-i", path, "-vn", "-lavfi",
                        f"showspectrumpic=s={W}x{H}:legend=0:mode=combined:color=intensity:scale=log:fscale=lin",
                        "-f", "image2pipe", "-vcodec", "png", "-"], capture_output=True, timeout=300)  # fmt: skip
    if p.returncode != 0 or not p.stdout:
        raise RuntimeError(p.stderr.decode("utf-8", "replace").strip()[-300:] or f"ffmpeg exited {p.returncode}")
    return p.stdout


def frame(png: bytes, rate: int, title: str, cutoff: float | None) -> bytes:
    """The spectrogram with its kHz scale, title and the low-pass line."""
    from PIL import Image, ImageDraw

    spec = Image.open(io.BytesIO(png)).convert("RGB").resize((W, H))
    out = Image.new("RGB", (W + LEFT + 8, H + TOP + 8), (20, 20, 20))
    out.paste(spec, (LEFT, TOP))
    d = ImageDraw.Draw(out)
    nyq = rate / 2

    def y(hz: float) -> int:
        return TOP + int(round(H * (1 - hz / nyq)))

    step = 2000 if nyq <= 24000 else 4000 if nyq <= 48000 else 8000
    for hz in range(0, int(nyq) + 1, step):
        d.line([(LEFT - 4, y(hz)), (LEFT - 1, y(hz))], fill=(200, 200, 200))
        d.text((4, y(hz) - 6), f"{hz // 1000} kHz", fill=(200, 200, 200))
    d.text((LEFT, 4), title, fill=(230, 230, 230))
    if cutoff:
        d.line([(LEFT, y(cutoff)), (LEFT + W, y(cutoff))], fill=(255, 60, 60), width=1)
        d.text((LEFT + W - 150, y(cutoff) - 14), f"low-pass {cutoff / 1000:.1f} kHz", fill=(255, 90, 90))
    buf = io.BytesIO()
    out.save(buf, "PNG", optimize=True)
    return buf.getvalue()


def render(path: str, title: str, cutoff: float | None = None) -> bytes:
    """The framed spectrogram of one track, from the cache when it is there."""
    from .compare import sample_rate

    target = os.path.join(cache_dir(), key(path, cutoff, title) + ".png")
    if os.path.exists(target):
        with open(target, "rb") as fh:
            return fh.read()
    rate = sample_rate(path)
    data = frame(draw(path, rate), rate, title, cutoff)
    tmp = target + f".{os.getpid()}.part"
    with open(tmp, "wb") as fh:
        fh.write(data)
    os.replace(tmp, target)
    return data
