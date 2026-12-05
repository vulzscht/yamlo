"""Where each copy of a double came from, and which copy is better.

Origin. Every file beets moved into the library is in a move log (the
movelog plugin: time, event, source, destination, item id, release): each
artist's <work dir>/<artist>/beets/moves.tsv, the intake's, a re-match's
<work dir>/rematch/<task>/moves.tsv, and any older tool's logs named in
`YAMLO_MOVE_LOGS` (globs, comma-separated). A copy's files are followed
back through later moves inside the library to the folder they first came
from. A refused candidate sits in the inbox: its artist's parked.tsv says
where it was parked from.

Which copy is better, from the copies alone (no reference rip):
  rip log     the EAC/XLD/CUERipper log kept with the copy (rip/ or its
              folder): tracks AccurateRip-verified, read errors (suspicious
              positions, damaged sectors, missing samples), test and copy
              CRCs that differ
  decode      ffmpeg's errors decoding each track
  spectrum    a brick-wall low-pass under 21 kHz in a lossless file: a lossy
              source (an MP3 at 16 kHz, 19.5 kHz, 20 kHz) re-encoded
  dynamics    the DR value (the loudness war's meter: top 20 % of 3-second
              blocks' RMS against the second-highest peak) and the samples at
              full scale: a louder, clipped remaster against a quieter one
  same audio  each track against the suggested copy's: the same samples
              shifted by a read offset (two rips of one pressing), or other
              audio (another mastering or pressing)

The better copy is decided criterion by criterion, in the order above (an
error-free decode first, a full spectrum, a log without errors, AccurateRip
over a log without it over none, then, only for other audio, two DR more
and less clipping); the first criterion that separates the copies decides,
with its reasons. When none does, no copy is called better.
"""

import glob
import os
import re
import subprocess
from collections import Counter

import numpy as np

from .text import decode_text

# ---- origin ----------------------------------------------------------------------------


def move_log_paths(settings) -> list[str]:
    from .navidrome import move_logs
    from .pipeline import work_dir

    work = work_dir(settings)
    out = move_logs(work) if work and os.path.isdir(work) else []
    if work:
        out += sorted(glob.glob(os.path.join(glob.escape(work), "rematch", "*", "moves.tsv")))
    for pattern in getattr(settings, "move_logs", ()) or ():
        out += sorted(glob.glob(pattern))
    return list(dict.fromkeys(out))


def _rows(path: str):
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                yield line.rstrip("\n").split("\t")
    except OSError:
        return


class Origins:
    """The move logs and parked lists, read once: where a library file or an
    inbox folder came from."""

    def __init__(self, settings):
        from .pipeline import work_dir

        self.library = os.path.normpath(str(settings.library_dir or "")) + os.sep
        self.by_dst: dict[str, tuple[str, str, str]] = {}
        for path in move_log_paths(settings):
            label = _label(path)
            for r in _rows(path):
                if len(r) >= 4 and r[2] and r[3]:
                    self.by_dst[r[3]] = (r[2], r[0], label)
        self.parked: dict[str, tuple[str, str, str]] = {}
        work = work_dir(settings)
        if work and os.path.isdir(work):
            for path in sorted(glob.glob(os.path.join(glob.escape(work), "*", "parked.tsv"))):
                label = os.path.basename(os.path.dirname(path))
                for r in _rows(path):
                    if len(r) >= 4 and r[3]:
                        self.parked[os.path.normpath(r[3])] = (r[2], r[0], label)

    def of_file(self, path: str) -> tuple[str, str, str] | None:
        """(source, time, log) of the first move into the library, followed
        back through later moves inside it."""
        hop, seen, last = self.by_dst.get(path), {path}, None
        while hop is not None and hop[0] not in seen:
            last = hop
            if not hop[0].startswith(self.library):
                break
            seen.add(hop[0])
            hop = self.by_dst.get(hop[0])
        return last

    def of_paths(self, paths: list[str]) -> list[dict]:
        """The folders a copy's files came from, the most files first."""
        by: dict[str, dict] = {}
        for p in paths:
            o = self.of_file(p)
            if o is None:
                continue
            d = by.setdefault(os.path.dirname(o[0]), {"folder": os.path.dirname(o[0]), "files": 0, "at": o[1],
                                                      "log": o[2]})  # fmt: skip
            d["files"] += 1
            d["at"] = min(d["at"], o[1])
        out = sorted(by.values(), key=lambda d: (-d["files"], d["folder"]))
        missing = len(paths) - sum(d["files"] for d in out)
        if missing and out:
            out.append({"folder": "", "files": missing, "at": "", "log": "not in a move log"})
        return out

    def of_folder(self, folder: str) -> list[dict]:
        o = self.parked.get(os.path.normpath(folder))
        return [{"folder": o[0], "files": 0, "at": o[1], "log": o[2]}] if o else []


def _label(path: str) -> str:
    """A move log's owner: the artist of <work>/<artist>/beets/moves.tsv, the
    task of rematch/<task>/moves.tsv, else the log's own path."""
    parts = os.path.normpath(path).split(os.sep)
    if len(parts) >= 3 and parts[-2] == "beets":
        return parts[-3]
    if len(parts) >= 3 and parts[-3] == "rematch":
        return f"rematch {parts[-2]}"
    return path


# ---- rip logs ----------------------------------------------------------------------------

RIPPERS = (("Exact Audio Copy", "EAC"), ("X Lossless Decoder", "XLD"), ("CUERipper", "CUERipper"),
           ("whipper", "whipper"), ("dBpoweramp", "dBpoweramp"), ("EZ CD Audio Converter", "EZ CD"))  # fmt: skip
ACCURATE = re.compile(r"accurately ripped", re.I)
NOT_IN_AR = re.compile(r"not present in (the )?accuraterip database|cannot be verified as accurate", re.I)
EAC_ERRORS = re.compile(r"^\s*(suspicious position|missing samples|timing problem|read error\b(?!\s*:))", re.I)
XLD_ERRORS = re.compile(r"(read error|skipped \(treated as error\)|damaged sector count|inconsistency in error"
                        r" sectors)\s*:\s*([1-9]\d*)", re.I)  # fmt: skip
TEST_CRC = re.compile(r"^\s*(?:test crc|crc32 hash \(test run\))\s*:?\s*([0-9A-F]{8})", re.I | re.M)
COPY_CRC = re.compile(r"^\s*(?:copy crc|crc32 hash)\s*:?\s*([0-9A-F]{8})", re.I | re.M)
ANY_CRC = re.compile(r"\bCRC\s*:?\s*([0-9A-F]{8})\b", re.I)
EAC_HEAD = re.compile(
    r"^\s*EAC(?![A-Za-z])", re.M
)  # an old or localised EAC log's first line: "EAC extraction logfile ..."
CHECKSUM = re.compile(r"==== log checksum|-----BEGIN XLD SIGNATURE-----", re.I)


def rip_logs(folder: str) -> list[str]:
    """The rip logs kept with a copy: in its folder, its rip/ and one level
    of other subfolders (a disc's)."""
    if not folder or not os.path.isdir(folder):
        return []
    out = glob.glob(os.path.join(glob.escape(folder), "*.log"))
    out += glob.glob(os.path.join(glob.escape(folder), "*", "*.log"))
    return sorted(set(out))


def parse_log(text: str) -> dict:
    """What a rip log says: the ripper, tracks AccurateRip-verified or not
    in its database, read errors, CRC pairs that differ, a checksum."""
    ripper = next((short for name, short in RIPPERS if name.lower() in text.lower()), "")
    if not ripper and EAC_HEAD.search(text):
        ripper = "EAC"
    lines = text.splitlines()
    accurate = sum(1 for x in lines if ACCURATE.search(x) and "all tracks" not in x.lower())
    not_in_ar = sum(1 for x in lines if NOT_IN_AR.search(x))
    errors = sum(1 for x in lines if EAC_ERRORS.search(x))
    errors += sum(int(m.group(2)) for x in lines for m in [XLD_ERRORS.search(x)] if m)
    copies = list(COPY_CRC.finditer(text))
    mismatched = 0
    for t in TEST_CRC.finditer(text):  # each test CRC against the copy CRC after it
        c = next((c for c in copies if c.start() > t.end()), None)
        mismatched += c is not None and c.group(1).upper() != t.group(1).upper()
    tracks = len(copies) or max(0, len(ANY_CRC.findall(text)) - len(TEST_CRC.findall(text)))
    return {"ripper": ripper or "unknown", "tracks": tracks, "accurate": accurate, "not_in_ar": not_in_ar,
            "errors": errors, "crc_mismatch": mismatched, "checksum": bool(CHECKSUM.search(text))}  # fmt: skip


def log_summary(folder: str) -> dict:
    """Every rip log of a copy, added up; `found` is 0 without one."""
    total = Counter()
    names = []
    rippers = []
    for path in rip_logs(folder):
        try:
            with open(path, "rb") as fh:
                raw = fh.read(4 << 20)
        except OSError:
            continue
        if raw[:200].count(b"\x00") > 20 and not raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            raw = b"\xff\xfe" + raw  # UTF-16LE without its BOM
        text, _ = decode_text(raw)
        p = parse_log(text)
        if p["ripper"] == "unknown" and not (p["tracks"] or p["accurate"]):
            continue  # not a rip log (a tool's own .log)
        names.append(os.path.basename(path))
        rippers.append(p.pop("ripper"))
        p["checksum"] = int(p["checksum"])
        total.update(p)
    out = {k: total.get(k, 0) for k in ("tracks", "accurate", "not_in_ar", "errors", "crc_mismatch", "checksum")}
    out.update(found=len(names), files=names, ripper=",".join(sorted(set(rippers))))
    return out


# ---- the audio ---------------------------------------------------------------------------------

CLIP = 32767
BLOCK_S = 3.0
FFT = 8192


def sample_rate(path: str) -> int:
    import mutagen

    try:
        f = mutagen.File(path)
        return int(getattr(f.info, "sample_rate", 0) or 0) or 44100
    except Exception:  # noqa: BLE001 -- ffmpeg reads it anyway; 44.1 kHz is the usual
        return 44100


def decode(path: str) -> tuple[bytes, int, int]:
    """(stereo s16le PCM, sample rate, decoder errors) of one track."""
    rate = sample_rate(path)
    p = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-i", path, "-vn", "-ac", "2",
                        "-ar", str(rate), "-f", "s16le", "-"], capture_output=True, timeout=1800)  # fmt: skip
    errs = sum(1 for x in p.stderr.decode("utf-8", "replace").splitlines() if x.strip())
    return p.stdout, rate, errs + (1 if p.returncode else 0)


def frames(pcm: bytes) -> np.ndarray:
    n = len(pcm) // 4 * 4
    return np.frombuffer(pcm[:n], dtype="<i2").reshape(-1, 2)


def dr_value(x: np.ndarray, rate: int) -> float | None:
    """The DR meter's value of a track (per channel, then the mean)."""
    block = int(rate * BLOCK_S)
    if len(x) < block:
        return None
    out = []
    for ch in range(x.shape[1]):
        s = x[: len(x) // block * block, ch].astype(np.float64) / 32768.0
        b = s.reshape(-1, block)
        rms = np.sqrt(2.0 * np.mean(b * b, axis=1))
        peaks = np.sort(np.max(np.abs(b), axis=1))
        peak2 = peaks[-2] if len(peaks) > 1 else peaks[-1]
        top = np.sort(rms)[-max(1, int(round(len(rms) * 0.2))) :]
        r = float(np.sqrt(np.mean(top * top)))
        if r <= 0 or peak2 <= 0:
            continue
        out.append(20 * np.log10(peak2 / r))
    return round(float(np.mean(out)), 1) if out else None


def band_levels(x: np.ndarray, rate: int, band: float = 250.0) -> tuple[np.ndarray, np.ndarray] | None:
    """(band start frequencies, mean power in dB) of the mono mix, from up
    to 48 Hann windows across the middle of the track."""
    mono = x.astype(np.float64).mean(axis=1) / 32768.0
    if len(mono) < FFT * 4:
        return None
    lo, hi = int(len(mono) * 0.1), int(len(mono) * 0.9) - FFT
    starts = np.linspace(lo, max(lo, hi), num=min(48, max(1, (hi - lo) // FFT)), dtype=int)
    win = np.hanning(FFT)
    power = np.zeros(FFT // 2 + 1)
    for s in starts:
        power += np.abs(np.fft.rfft(mono[s : s + FFT] * win)) ** 2
    power /= len(starts)
    freqs = np.fft.rfftfreq(FFT, 1.0 / rate)
    edges = np.arange(0, rate / 2, band)
    levels = np.array([power[(freqs >= f) & (freqs < f + band)].mean() for f in edges])
    return edges, 10 * np.log10(levels + 1e-20)


def cutoff(x: np.ndarray, rate: int) -> float | None:
    """The frequency of a brick-wall low-pass between 11 kHz and 1 kHz under
    Nyquist (everything above it 25 dB or more under the bands just below),
    or None: content reaches the top."""
    bl = band_levels(x, rate)
    if bl is None:
        return None
    edges, db = bl
    if db[(edges >= 1000) & (edges < 10000)].max() < -90:
        return None  # silence: nothing to tell
    for i, f in enumerate(edges):
        if f < 11000 or f > rate / 2 - 1000 or i < 2 or i + 1 >= len(edges):
            continue
        below = db[i - 2 : i].mean()
        if db[i + 1 :].max() <= below - 25 and db[i] <= below - 10:
            return float(f)
    return None


def analyse(pcm: bytes, rate: int) -> dict:
    x = frames(pcm)
    if not len(x):
        return {"seconds": 0, "dr": None, "clipped": 0, "peak": 0, "cutoff": None}
    peak = int(np.max(np.abs(x.astype(np.int32))))
    return {"seconds": round(len(x) / rate, 1), "dr": dr_value(x, rate),
            "clipped": int(np.count_nonzero(np.abs(x.astype(np.int32)) >= CLIP)),
            "peak": round(float(20 * np.log10(max(peak, 1) / 32768.0)), 2), "cutoff": cutoff(x, rate)}  # fmt: skip


def find_shift(a: bytes, b: bytes, rate: int) -> dict | None:
    """b's audio inside a: the shift in samples (b's sample n is a's n +
    shift) and how many overlapping samples differ, or None (other audio).
    A one-second window of b (not digital silence) is looked up in a."""
    fa, fb = frames(a), frames(b)
    if not len(fa) or not len(fb):
        return None
    win = min(rate, len(fb) // 2)
    for frac in (1 / 3, 1 / 2, 2 / 3, 1 / 6):
        w0 = int(len(fb) * frac)
        w = fb[w0 : w0 + win]
        if len(w) < win or np.count_nonzero(w) < w.size * 0.9:
            continue
        needle, hay = w.tobytes(), fa.tobytes()
        pos = hay.find(needle)
        while pos != -1 and pos % 4:
            pos = hay.find(needle, pos + 1)
        if pos == -1:
            return None
        shift = pos // 4 - w0
        oa, ob = max(0, shift), max(0, -shift)
        n = min(len(fa) - oa, len(fb) - ob)
        diff = int(np.count_nonzero(np.any(fa[oa : oa + n] != fb[ob : ob + n], axis=1)))
        return {"shift": int(shift), "overlap": int(n), "differ": diff}
    return None


# ---- one double --------------------------------------------------------------------------------


def album_facts(tracks: list[dict], fmt: str) -> dict:
    drs = [t["dr"] for t in tracks if t.get("dr") is not None]
    cuts = [t["cutoff"] for t in tracks if t.get("cutoff")]
    lossless = all(f in ("FLAC", "ALAC", "APE", "WAV", "WavPack", "AIFF", "TTA") for f in fmt.split(",") if f)
    return {"tracks": len(tracks), "dr": round(sum(drs) / len(drs)) if drs else None,
            "clipped": sum(t["clipped"] for t in tracks), "seconds": round(sum(t["seconds"] for t in tracks)),
            "peak": max((t["peak"] for t in tracks), default=0), "decode_errors": sum(t["errors"] for t in tracks),
            "cutoff_tracks": len(cuts), "cutoff_khz": round(min(cuts) / 1000, 2) if cuts else None,
            "track_cutoffs": [t.get("cutoff") for t in tracks],
            "lossy_source": bool(lossless and cuts and len(cuts) * 2 >= len(tracks))}  # fmt: skip


def same_text(pairs: list[dict | None]) -> str:
    found = [p for p in pairs if p]
    if not pairs:
        return ""
    if not found:
        return f"other audio in all {len(pairs)} tracks"
    shifts = Counter(p["shift"] for p in found)
    shift, _ = shifts.most_common(1)[0]
    text = f"the same audio in {len(found)} of {len(pairs)} tracks"
    text += f", shifted {shift:+d} samples (a read offset)" if shift else ", sample for sample"
    if d := differ_text(pairs):
        text += f"; {d}"
    return text


def differ_text(pairs: list[dict | None]) -> str:
    """ "676 samples differ, in track 3" over the tracks found the same."""
    bad = [(i + 1, p["differ"]) for i, p in enumerate(pairs) if p and p["differ"]]
    if not bad:
        return ""
    n = sum(x for _, x in bad)
    return f"{n} samples differ, in track{'s' if len(bad) > 1 else ''} {', '.join(str(i) for i, _ in bad)}"


def rank(copies: list[dict], same_audio: bool, differ: str = "") -> tuple[str | None, list[str]]:
    """The better copy's id and why, criterion by criterion; (None, why
    not) when no criterion separates them."""
    live = [c for c in copies if c.get("checks")]
    if len(live) < 2:
        return None, ["fewer than two copies could be read"]

    def a(c):
        return c["checks"]["audio"]

    def lg(c):
        return c["checks"]["log"]

    criteria = [
        ("decodes without errors", lambda c: a(c)["decode_errors"] > 0,
         lambda c: f"{a(c)['decode_errors']} decode errors" if a(c)["decode_errors"] else "decodes clean", 1),
        ("a full spectrum", lambda c: a(c)["lossy_source"],
         lambda c: (f"a low-pass at {a(c)['cutoff_khz']} kHz in {a(c)['cutoff_tracks']} tracks (a lossy source?)"
                    if a(c)["lossy_source"] else "full spectrum"), 1),
        ("a rip log without errors", lambda c: lg(c)["found"] > 0 and (lg(c)["errors"] + lg(c)["crc_mismatch"]) > 0,
         lambda c: (f"rip log: {lg(c)['errors']} read errors, {lg(c)['crc_mismatch']} CRC mismatches"
                    if lg(c)["errors"] + lg(c)["crc_mismatch"] else "rip log without errors"), 1),
        ("AccurateRip", lambda c: 0 if lg(c)["found"] and lg(c)["accurate"] and lg(c)["accurate"] >= c["tracks"]
         else 1,
         lambda c: (f"{lg(c)['accurate']} of {c['tracks']} tracks AccurateRip-verified" if lg(c)["found"]
                    else "no rip log"), 1),
    ]  # fmt: skip
    if not same_audio:
        criteria += [
            (
                "more dynamics",
                lambda c: -(a(c)["dr"] or 0),
                lambda c: f"DR {a(c)['dr']}" if a(c)["dr"] is not None else "DR unknown",
                2,
            ),
            (
                "less clipping",
                lambda c: a(c)["clipped"] > 10 * a(c)["tracks"],
                lambda c: f"{a(c)['clipped']} samples at full scale",
                1,
            ),
        ]
    for name, key, text, margin in criteria:
        vals = {c["id"]: key(c) for c in live}
        best = min(vals.values())
        rest = [v for v in vals.values() if v != best]
        if not rest or min(rest) - best < margin:
            continue  # a tie, or closer than the margin: this criterion does not separate them
        winners = [c for c in live if vals[c["id"]] == best]
        if len(winners) == 1:
            w = winners[0]
            others = "; ".join(f"{c['id']}: {text(c)}" for c in live if c is not w)
            return w["id"], [f"{name}: {text(w)} (against {others})"]
        live = winners
    if same_audio and differ:
        tail = f"the same audio, but {differ}: one rip has a read error, and nothing here says which"
    else:
        tail = "the same audio: either can go" if same_audio else "no check tells them apart: listen"
    return None, [tail]


def track_paths(lib, copy: dict) -> list[str]:
    from . import picks

    if copy.get("album_id"):
        a = lib.get_album(int(copy["album_id"]))
        if a is None:
            return []
        items = sorted(a.items(), key=lambda i: (i.disc or 0, i.track or 0, os.fsdecode(i.path)))
        return [os.fsdecode(i.path) for i in items]
    return picks.audio_files(copy.get("dir") or "") if copy.get("dir") and os.path.isdir(copy["dir"]) else []


def compare(settings, copies: list[dict], keep_id: str, stopping=lambda: False) -> list[dict]:
    """Every copy with its origin and checks, each against the suggested
    copy; the better one carries `better` (its reasons). Copies are dicts as
    the doubles row keeps them; returns them updated."""
    from . import db, doubles, tasks

    lib = doubles.open_library(settings)
    origins = Origins(settings)
    keep = next((c for c in copies if c["id"] == keep_id), copies[0] if copies else None)
    paths = {c["id"]: track_paths(lib, c) for c in copies}
    for c in copies:
        c.pop("better", None)
        if not paths[c["id"]]:
            c["checks"] = None
            continue
        c["origin"] = origins.of_paths(paths[c["id"]]) if c.get("album_id") else origins.of_folder(c.get("dir", ""))
    same_all, differs = True, []
    pair_cache: dict[str, dict] = {}
    for c in copies:
        if not paths[c["id"]]:
            continue
        tracks, pairs = [], []
        kp = paths[keep["id"]] if keep is not None and c is not keep else []
        for i, p in enumerate(paths[c["id"]]):
            if stopping():
                raise tasks.Interrupted()
            pcm, rate, errs = decode(p)
            t = analyse(pcm, rate)
            t["errors"] = errs
            tracks.append(t)
            if i < len(kp):
                kpcm, krate, _ = decode(kp[i])
                pairs.append(find_shift(kpcm, pcm, rate) if krate == rate else None)
            del pcm
        if c is not keep and kp:
            same_all = same_all and bool(pairs) and all(pairs) and len(kp) == len(paths[c["id"]])
            if d := differ_text(pairs):
                differs.append(f"{c['id']}: {d}")
            pair_cache[c["id"]] = {"text": same_text(pairs), "found": sum(1 for x in pairs if x),
                                   "pairs": len(pairs)}  # fmt: skip
        c["checks"] = {"audio": album_facts(tracks, c.get("formats", "")), "log": log_summary(c.get("dir", "")),
                       "vs_suggested": pair_cache.get(c["id"]), "at": db.now()}  # fmt: skip
    best, why = rank(copies, same_all, "; ".join(differs))
    for c in copies:
        if c["id"] == best:
            c["better"] = why
    for c in copies:
        if c.get("checks") is not None:
            c["checks"]["verdict"] = why if best is None else []
    return copies
