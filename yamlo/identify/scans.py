"""Reading a release's numbers off its scans: zbar for barcodes, tesseract
for the digits printed under a barcode and for catalogue numbers."""

import hashlib
import os
import re
import subprocess
import tempfile
import threading
from collections.abc import Iterator

from ..text import IMAGE_EXTS, SKIP_DIRS, ext_of
from .toc import valid_barcode

# a catalogue number as printed: VICL-60201, KSLA-0051, VIZL-137, SVWC 7012,
# VICL-60201~2 (a set). The digits-only European kind (74321 75819 2) is
# left out of searches: OCR finds such numbers everywhere. A candidate's own
# catalogue number, whatever its shape, is looked for on the scans as text.
CATNO = re.compile(r"(?<![A-Z0-9])([A-Z]{2,5})\s?[-‐–—_.]?\s?(\d{3,6})(?:\s?[~〜～-]\s?\d{1,2})?(?![0-9])")
NOT_CATNO = {"ISBN", "ISSN", "ISRC", "JASRAC", "JAN", "TEL", "FAX", "VOL", "NO", "DISC", "DISK", "CD", "DVD",
             "TRACK", "MP", "POS", "AAD", "ADD", "DDD", "KHZ", "BIT", "RPM", "TOTAL", "TIME", "MADE", "PRINTED",
             "JAPAN", "TOKYO", "RECORDS", "PHONE", "ZIP", "PO", "BOX", "SUITE", "ROOM", "STEREO", "MONO"}  # fmt: skip
BARCODE_TEXT = re.compile(r"(?<![\d])(\d(?:[ -]?\d){11,13})(?![\d])")
# back covers, obis, spines, trays and disc faces carry the numbers; fronts rarely
SCAN_FIRST = re.compile(r"back|rear|obi|spine|tray|inlay|inside|label|matrix|cd|disc|disk|ura|後", re.I)
SCAN_LAST = re.compile(r"front|cover|folder|book", re.I)


def scan_images(unit: str, limit: int) -> tuple[list[str], int]:
    """(images, empty): the scans to read, best first, and how many are
    0-byte files (an unfinished download)."""
    out, empty = [], 0
    for dp, dns, fns in os.walk(unit):
        dns[:] = sorted(d for d in dns if d not in SKIP_DIRS and not d.startswith((".", "@")))
        for f in fns:
            if ext_of(f) in IMAGE_EXTS and not f.startswith("."):
                p = os.path.join(dp, f)
                try:
                    if os.path.getsize(p) == 0:
                        empty += 1
                        continue
                except OSError:
                    continue
                out.append(p)

    def rank(p: str):
        name = os.path.basename(p)
        return (0 if SCAN_FIRST.search(name) else 2 if SCAN_LAST.search(name) else 1, p)

    return sorted(out, key=rank)[:limit], empty


def zbar(path: str) -> set[str]:
    """EAN/UPC codes zbarimg reads on an image (it scans both directions)."""
    try:
        r = subprocess.run(["zbarimg", "-q", "--raw", "-Sdisable", "-Sean13.enable", "-Supca.enable", path],
                           capture_output=True, text=True, timeout=120)  # fmt: skip
    except (subprocess.TimeoutExpired, OSError):
        return set()
    return {c for c in r.stdout.split() if valid_barcode(c)}


class Ocr:
    """tesseract on a scan, greyscale, scaled to ~2,400 px on the long side;
    turned 90/270 degrees for spines. The text is cached in `cache_dir`, by
    path, size, mtime, rotation and language."""

    def __init__(self, cache_dir: str, lang: str = "eng"):
        self.dir = cache_dir
        os.makedirs(self.dir, exist_ok=True)
        self.lang = lang
        self.calls = 0

    def text(self, path: str, rot: int) -> str:
        try:
            st = os.stat(path)
        except OSError:
            return ""
        key = hashlib.sha1(f"{path}\0{st.st_size}\0{int(st.st_mtime)}\0{rot}\0{self.lang}".encode()).hexdigest()
        cached = os.path.join(self.dir, key + ".txt")
        if os.path.exists(cached):
            with open(cached, encoding="utf-8") as fh:
                return fh.read()
        from PIL import Image

        Image.MAX_IMAGE_PIXELS = None
        tmp = os.path.join(tempfile.gettempdir(), f"yamlo-ocr-{os.getpid()}-{threading.get_ident()}.png")
        try:
            with Image.open(path) as im:
                im = im.convert("L")
                if min(im.size) < 250:
                    text = ""
                else:
                    long_side = max(im.size)
                    if long_side > 3000 or long_side < 1200:
                        f = 2400 / long_side
                        im = im.resize((round(im.size[0] * f), round(im.size[1] * f)))
                    if rot:
                        im = im.rotate(rot, expand=True)
                    im.save(tmp)
                    self.calls += 1
                    r = subprocess.run(["tesseract", tmp, "stdout", "-l", self.lang, "--psm", "11"],
                                       capture_output=True, text=True, timeout=300,
                                       env=dict(os.environ, OMP_THREAD_LIMIT="1"))  # fmt: skip
                    text = r.stdout
        except Exception:  # noqa: BLE001  (an unreadable or odd image: no text)
            text = ""
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        with open(cached, "w", encoding="utf-8") as fh:
            fh.write(text)
        return text


def text_barcodes(text: str) -> set[str]:
    return {c for c in (re.sub(r"\D", "", m) for m in BARCODE_TEXT.findall(text)) if valid_barcode(c)}


def text_catnos(text: str) -> list[str]:
    """Catalogue numbers worth a search: 3-5 letters and 3-6 digits
    (VICL-60201, KSLA-0051, VIZL-137). Shorter or digits-first ones only
    count when a candidate carries them."""
    t = text.upper()
    return [
        f"{m.group(1)}-{m.group(2)}" for m in CATNO.finditer(t) if len(m.group(1)) >= 3 and m.group(1) not in NOT_CATNO
    ]


def ocr_passes(images: list[str], ocr: Ocr, max_calls: int) -> Iterator[tuple[str, int, str]]:
    """(image, rotation, text) for every image upright, then turned 90 and
    270 degrees, at most max_calls tesseract runs; a generator, so the
    caller stops as soon as it has what it needs."""
    n = 0
    for rot in (0, 90, 270):
        for img in images:
            if n >= max_calls:
                return
            n += 1
            yield img, rot, ocr.text(img, rot)
