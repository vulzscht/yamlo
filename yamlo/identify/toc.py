"""Disc IDs and TOCs: from rip logs, cue sheets and track lengths.

Disc ID: sha1 over "%02X%02X" first/last track + 100 x "%08X" offsets
(lead-out first; +150 sectors of lead-in), base64 with +/= as ._-
(https://musicbrainz.org/doc/Disc_ID_Calculation).
"""

import base64
import hashlib
import os
import re

from mutagen import File as MFile

from ..text import decode_text, ext_of

# "  1  |  0:00.00 |  4:17.32 |   0    |  19306  " (EAC, XLD, CUETools)
TOC_ROW = re.compile(r"^\s*(\d{1,2})\s*\|\s*[\d:.]+\s*\|\s*[\d:.]+\s*\|\s*(\d+)\s*\|\s*(\d+)\s*$")
CATALOG = re.compile(r"^\s*CATALOG\s+(\d{12,14})\s*$", re.M)
LOSSLESS = {"flac", "wav", "ape", "wv", "tta", "tak", "aif", "aiff"}
SECTOR = 588  # samples per CD sector at 44.1 kHz
LEAD_IN = 150
# a second session's gap: an enhanced CD's data track sits after it
SESSION_GAP = 11400

Toc = tuple[str, str]  # (Disc ID, "first last leadout offset...")


def valid_barcode(code: str) -> bool:
    """EAN-13 / UPC-A / EAN-14 check digit; placeholders (all one digit) out."""
    if not code.isdigit() or len(set(code)) == 1 or len(code) not in (12, 13, 14):
        return False
    digits = [int(c) for c in code[:-1]][::-1]
    total = sum(d * (3 if i % 2 == 0 else 1) for i, d in enumerate(digits))
    return (10 - total % 10) % 10 == int(code[-1])


def same_barcode(a: str, b: str) -> bool:
    return a.lstrip("0") == b.lstrip("0")


def norm(s: str) -> str:
    """A catalogue number or OCR line compared as letters and digits only."""
    return re.sub(r"[^A-Z0-9]", "", s.upper())


# OCR confuses these; folded the same way on both sides of a comparison
FOLD = str.maketrans("OQILSBZ", "0011582")


def disc_id(first: int, last: int, leadout: int, offsets: list[int]) -> str:
    s = f"{first:02X}{last:02X}{leadout:08X}" + "".join(f"{o:08X}" for o in offsets) + "0" * 8 * (99 - len(offsets))
    return base64.b64encode(hashlib.sha1(s.encode()).digest()).decode().translate(str.maketrans("+/=", "._-"))


def toc_string(first: int, last: int, leadout: int, offsets: list[int]) -> str:
    return " ".join(str(x) for x in [first, last, leadout] + offsets)


def from_sectors(starts: list[int], end_of_last: int) -> Toc:
    """starts: track start sectors (0-based, as logs print them); the last
    audio track's end sector. -> (Disc ID, TOC) with the 150-sector lead-in."""
    offs = [s + LEAD_IN for s in starts]
    leadout = end_of_last + 1 + LEAD_IN
    return disc_id(1, len(offs), leadout, offs), toc_string(1, len(offs), leadout, offs)


def log_text_tocs(text: str) -> list[Toc]:
    tocs, rows = [], []
    for line in text.splitlines() + [""]:
        m = TOC_ROW.match(line)
        if m:
            rows.append((int(m.group(1)), int(m.group(2)), int(m.group(3))))
            continue
        if rows:
            rows.sort()
            # an enhanced CD: a data track after the gap of a second session.
            # The Disc ID ignores it, and its lead-out is where the gap begins.
            if len(rows) > 1 and rows[-1][1] - rows[-2][2] > 11000:
                end = rows[-1][1] - SESSION_GAP - 1
                rows = rows[:-1]
            else:
                end = rows[-1][2]
            if [r[0] for r in rows] == list(range(1, len(rows) + 1)):
                tocs.append(from_sectors([r[1] for r in rows], end))
            rows = []
    return list(dict.fromkeys(tocs))


def log_tocs(path: str) -> list[Toc]:
    """Every TOC table in a rip log (UTF-16 as EAC writes it, or text)."""
    try:
        with open(path, "rb") as fh:
            b = fh.read(400000)
    except OSError:
        return []
    if b[:2] in (b"\xff\xfe", b"\xfe\xff"):
        t = b.decode("utf-16", "replace")
    else:
        t, _ = decode_text(b)
    return log_text_tocs(t)


def cue_info(path: str, audio_here: list[str]) -> tuple[str | None, Toc | None]:
    """(barcode or None, TOC or None). A TOC only for an image cue (one FILE,
    2+ tracks) whose image is here and is 44.1 kHz; the FILE line is matched
    by stem, since rippers often name a .wav that was compressed later."""
    try:
        with open(path, "rb") as fh:
            text, _ = decode_text(fh.read(1 << 20))
    except OSError:
        return None, None
    m = CATALOG.search(text)
    barcode = m.group(1) if m else None
    files = re.findall(r'^\s*FILE\s+"?(.+?)"?\s+\w+\s*$', text, re.M)
    idx = [int(a) * 4500 + int(b) * 75 + int(c)
           for a, b, c in re.findall(r"^\s*INDEX\s+0?1\s+(\d+):(\d+):(\d+)", text, re.M)]  # fmt: skip
    if len(files) != 1 or len(idx) < 2:
        return barcode, None
    stem = os.path.splitext(os.path.basename(files[0].replace("\\", "/")))[0].lower()
    img = next((a for a in audio_here if os.path.splitext(os.path.basename(a))[0].lower() == stem), None)
    if not img:
        return barcode, None
    try:
        info = MFile(img).info
        if info.sample_rate != 44100:
            return barcode, None
        frames = round(info.length * 75)
    except Exception:  # noqa: BLE001
        return barcode, None
    return barcode, from_sectors(idx, frames - 1)


def tracks_toc(audio: list[str]) -> Toc | None:
    """A TOC from the lengths of a gapless lossless rip: every track 44.1 kHz
    and a whole number of 588-sample sectors."""
    tracks = [a for a in audio if ext_of(a) in LOSSLESS]
    if len(tracks) < 2 or len(tracks) != len(audio):
        return None
    lens = []
    for a in sorted(tracks):
        try:
            info = MFile(a).info
            n = getattr(info, "total_samples", 0) or round(info.length * info.sample_rate)
        except Exception:  # noqa: BLE001
            return None
        if info.sample_rate != 44100 or n % SECTOR:
            return None
        lens.append(n // SECTOR)
    starts, pos = [], 0
    for n in lens:
        starts.append(pos)
        pos += n
    return from_sectors(starts, pos - 1)
