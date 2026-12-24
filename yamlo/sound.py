"""How copies of one album sound against each other: whether two are the same
master, and how much dynamic range each has left.

Both go by a few tracks that all the copies have.

  same master  a passage of 12 seconds out of each track, shifted onto the
               other copy's until they agree best. What is left after taking
               one from the other tells: nothing, or 35 dB below it.
  range        the TT meter's way, over whole tracks: the second highest peak
               of 3-second blocks over the loudness of the loudest fifth of
               them, in dB. A louder, more compressed master has less. Two
               copies of one master have the same, so one is measured.

Audio is read block by block and only the passages are kept, so an album of
many copies stays within a few hundred MB."""

import subprocess

import numpy as np

from .audio import wv_image

RATE = 44100
BLOCK = 3  # seconds
PASSAGE = 4 * BLOCK
COARSE = 8  # samples taken as one for the first look at the shift
SAME = -35.0  # dB: what is left of two passages of one master


def _decoder(path: str, at: float, seconds: float) -> list[subprocess.Popen]:
    out = ["-map", "0:a:0", "-f", "s16le", "-ac", "2", "-ar", str(RATE), "-"]
    quiet = {"stdout": subprocess.PIPE, "stderr": subprocess.DEVNULL}
    ff = ["ffmpeg", "-nostdin", "-v", "error", "-threads", "1"]
    if image := wv_image(path):  # an ISO with WavPack in it: ffmpeg does not find the audio
        cut = [f"--skip={int(at * image.rate)}", f"--until=+{int(seconds * image.rate)}"]
        a = subprocess.Popen(["wvunpack", "-q", *cut, "-o", "-", path], stdin=subprocess.DEVNULL, **quiet)
        b = subprocess.Popen([*ff, "-i", "pipe:0", *out], stdin=a.stdout, **quiet)
        a.stdout.close()
        return [b, a]
    cut = ["-ss", f"{at:.4f}", "-t", f"{seconds:.3f}"]
    return [subprocess.Popen([*ff, *cut, "-i", path, *out], stdin=subprocess.DEVNULL, **quiet)]


def _blocks(path: str, at: float, seconds: float):
    """A stretch of a file, block by block, as far as it decodes."""
    procs, size = _decoder(path, at, seconds), RATE * BLOCK * 4
    try:
        while len(b := procs[0].stdout.read(size)) == size:
            yield np.frombuffer(b, "<i2").reshape(-1, 2)
    finally:
        for p in procs:
            p.stdout.close()
            p.kill()
            p.wait()


def passage(path: str, at: float) -> np.ndarray | None:
    """The passage that starts there; None when it cannot be decoded."""
    got = list(_blocks(path, at, PASSAGE))
    return np.concatenate(got) if len(got) * BLOCK >= PASSAGE - BLOCK else None


def dynamic_range(path: str, at: float, seconds: float) -> float | None:
    """The range of one track. None when it cannot be decoded that far."""
    loud, peaks = [], []
    for x in _blocks(path, at, seconds):
        y = x.astype(np.float32) / 32768
        loud.append(np.sqrt(2 * (y * y).mean(0)))
        peaks.append(np.abs(y).max(0))
    if len(loud) < max(2, seconds // BLOCK - 1):
        return None
    loudest = np.sort(np.array(loud), 0)[-max(1, len(loud) // 5) :]
    top = np.sort(np.array(peaks), 0)[-2]
    level = np.sqrt((loudest**2).mean(0))
    heard = level > 1e-4  # a silent channel has no range
    return float(np.mean(20 * np.log10(top[heard] / level[heard]))) if heard.any() else None


def _shift(a: np.ndarray, b: np.ndarray) -> int:
    """How many samples later `a` has what `b` has: found roughly on every
    few samples taken as one, then to the sample around that."""
    x, y = a.mean(1, dtype=np.float32), b.mean(1, dtype=np.float32)
    p, q = (v[: len(v) // COARSE * COARSE].reshape(-1, COARSE).mean(1) for v in (x, y))
    n = 1 << (len(p) + len(q)).bit_length()
    fit = np.abs(np.fft.irfft(np.fft.rfft(p, n) * np.conj(np.fft.rfft(q, n)), n))
    rough = int(np.argmax(fit))
    rough = (rough - n if rough > n // 2 else rough) * COARSE

    def fits(lag: int) -> float:
        u, v = (x[lag:], y) if lag >= 0 else (x, y[-lag:])
        m = min(len(u), len(v), 4 * RATE)
        return abs(float(np.dot(u[:m], v[:m]))) / m if m else 0.0

    return max(range(rough - 2 * COARSE, rough + 2 * COARSE + 1), key=fits)


def left_over(a: np.ndarray, b: np.ndarray) -> float | None:
    """How much of `a` is left, in dB, once `b` is laid over it and taken
    off: shifted and turned up or down to fit. None when there is nothing to
    lay over."""
    lag = _shift(a, b)
    u, v = (a[lag:], b) if lag >= 0 else (a, b[-lag:])
    m = min(len(u), len(v))
    if m < RATE:
        return 0.0
    if np.array_equal(u[:m], v[:m]):
        return -200.0 if u[:m].any() else None
    u, v = u[:m].astype(np.float64), v[:m].astype(np.float64)
    power = float((u * u).mean())
    if not power or not (v * v).any():
        return None
    gain = float((u * v).sum() / (v * v).sum())
    return 10 * float(np.log10(max(float(((u - gain * v) ** 2).mean()), 1e-12) / power))


def same_master(a: list, b: list) -> bool | None:
    """Two copies by the passages of the tracks both have; None without any.
    Most of them decide: pressings of one master can differ for a few seconds
    of one track."""
    left = [left_over(x, y) for x, y in zip(a, b, strict=True) if x is not None and y is not None]
    said = [v < SAME for v in left if v is not None]
    return 2 * sum(said) > len(said) if said else None
