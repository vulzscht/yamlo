"""Lossless files that were probably made from an MP3.

An MP3 encoder throws away everything above a frequency that depends on its
bit rate (about 16 kHz at 128 kbit/s, 19 at 192, 20 at 320), so the spectrum
of a file made from one falls off a cliff there. Three pieces of 20 seconds
are looked at, in bands of 100 Hz: the steepest fall between 14.5 and 20.7
kHz, and what is left above it. A steep enough fall is a sign, not a proof (a
few old masters were cut like that, and a variable bit rate MP3 leaves no
cliff at all), so nothing is ever deleted for it: a person looks at the
spectrogram and decides.

The limits were measured on CD rips and their own MP3 copies: every copy at
128, 192 and 320 kbit/s was found, no original was. Files of 44.1 and 48 kHz
and at least a minute are looked at; the rest cannot be told this way.
"""

import subprocess

import mutagen
import numpy as np

from .text import LOSSLESS_CODECS

RATES = (44100, 48000)
SHORTEST = 60  # seconds
PIECES, SECONDS = (0.2, 0.45, 0.7), 20
N = 8192
WINDOW = np.hanning(N)
BAND = 100  # Hz
HIGHEST = 20200  # a cliff above this is the CD's own end
STEEP, STEPPED, SILENT = 28, 14, -5  # dB


def _levels(path: str, at: float, rate: int) -> np.ndarray | None:
    p = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-threads", "1", "-ss", str(at), "-t", str(SECONDS),
                        "-i", path, "-vn", "-ac", "2", "-ar", str(rate), "-f", "s16le", "-"],
                       capture_output=True, timeout=300)  # fmt: skip
    x = np.frombuffer(p.stdout[: len(p.stdout) // 4 * 4], "<i2").reshape(-1, 2).astype(float).mean(axis=1)
    n = len(x) // N
    if n < 8:
        return None
    power = (np.abs(np.fft.rfft(x[: n * N].reshape(n, N) * WINDOW, axis=1)) ** 2).mean(axis=0) / (WINDOW**2).sum()
    f = np.fft.rfftfreq(N, 1 / rate)
    return np.array([10 * np.log10(power[(f >= a) & (f < a + BAND)].mean() + 1e-9) for a in range(0, 22000, BAND)])


def cliff(levels: np.ndarray) -> tuple[float, int, float]:
    """(how far it falls in dB, at which Hz, the level above it)."""
    best = (0.0, 0, 0.0)
    for i in range(145, 208):
        fall = levels[i - 5 : i].mean() - levels[i + 2 : i + 7].mean()
        if fall > best[0]:
            best = (float(fall), i * BAND, float(levels[i + 2 : 215].mean()))
    return best


def is_cut(fall: float, hz: int, above: float) -> bool:
    return hz <= HIGHEST and (fall >= STEEP or (fall >= STEPPED and above <= SILENT))


def look(path: str) -> dict | None:
    """{"hz", "fall", "cut"} of a lossless file; None when it is not one, or
    cannot be told."""
    from .decode import codec_of

    try:
        f = mutagen.File(path)
        info = f.info
        if codec_of(f) not in LOSSLESS_CODECS or info.sample_rate not in RATES or info.length < SHORTEST:
            return None
        got = [x for x in (_levels(path, info.length * p, info.sample_rate) for p in PIECES) if x is not None]
    except Exception:  # noqa: BLE001 -- what does not read, the decode says
        return None
    if not got:
        return None
    fall, hz, above = cliff(np.mean(got, axis=0))
    return {"hz": hz, "fall": round(fall, 1), "cut": is_cut(fall, hz, above)}
