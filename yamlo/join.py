"""Two scans of one sleeve joined into one image: a 12" sleeve does not fit a
flatbed scanner, so it is scanned in two parts that overlap.

`plan(a, b)` finds where the parts overlap. Both are shrunk by one factor
(the same scanner, the same scale), and every placement of one part below,
or right of, the other (either part first, shifted a little sideways) is
scored by the mean difference over the overlap, each side's mean taken out
(two scans differ in brightness). The search runs coarse, then finer around
the best placement, then finer again. `joined(...)` lays the parts out as
planned and blends across the overlap, so the scans meet without a seam.

The parts are only read. The plan is the same every time for the same
files: the page's preview and the apply cut the same pixels."""

import numpy as np
from PIL import Image, ImageChops, ImageOps

from . import thumbs

LEVELS = (100, 400, 1600)  # px, the long side of the bigger part at each pass of the search
MIN_OVERLAP = 0.08  # of the shorter part's length along the join
SHIFT = 0.06  # of the narrower part's width: the most one part sits sideways of the other
MIN_COVER = 0.5  # of the narrower part's width that the two share across the join
DOUBTFUL = 16  # a mean difference over this: the two are likely not parts of one image


class NoJoin(Exception):
    """The parts cannot be laid out one beside the other."""


def oriented_size(path: str) -> tuple[int, int]:
    with Image.open(path) as im:
        w, h = im.size
        return (h, w) if im.getexif().get(0x0112, 1) in (5, 6, 7, 8) else (w, h)


def load(path: str, scale: float, mode: str) -> Image.Image:
    """The image as the page shows it (its EXIF orientation applied), its
    sides times `scale`, decoded at no more than that needs."""
    w, h = oriented_size(path)
    size = (max(1, round(w * scale)), max(1, round(h * scale)))
    with Image.open(thumbs.source(path)) as im:
        im.draft(mode, (size[0], size[1]) if im.getexif().get(0x0112, 1) not in (5, 6, 7, 8) else (size[1], size[0]))
        if im.getexif().get(0x0112, 1) != 1:
            im = ImageOps.exif_transpose(im)
        im = im.convert(mode)
        return im.resize(size, Image.Resampling.BILINEAR) if im.size != size else im


def _search(A, B, ats, shifts, min_ov: int) -> tuple[float, int, int] | None:
    """B below A: B's top at A's row `at`, B's left at A's column `shift`."""
    best = None
    ha, wa = A.shape
    hb, wb = B.shape
    cover = MIN_COVER * min(wa, wb)
    for at in ats:
        ov = min(ha - at, hb)
        if at < 1 or ov < min_ov or at + hb <= ha:
            continue
        for shift in shifts:
            x0, x1 = max(0, shift), min(wa, wb + shift)
            if x1 - x0 < cover:
                continue
            a, b = A[at:at + ov, x0:x1], B[:ov, x0 - shift:x1 - shift]  # fmt: skip
            e = float(np.abs((a - a.mean()) - (b - b.mean())).mean())
            if best is None or e < best[0]:
                best = (e, at, shift)
    return best


def plan(a: str, b: str) -> dict:
    """Where the parts at paths a and b overlap: {"first": 0 or 1 (the part
    on top or on the left), "axis": "y" (one below the other) or "x" (side
    by side), "at", "shift" (the second part's place in the first's
    pixels, along the join and across it), "size": [w, h] of the joined
    image, "err": the mean difference left (0-255)}."""
    sizes = [oriented_size(a), oriented_size(b)]
    big = max(max(s) for s in sizes)
    grays = [[np.asarray(load(p, lv / big, "L"), np.float32) for p in (a, b)] for lv in LEVELS]
    best = None
    for first in (0, 1):
        for axis in ("y", "x"):
            prev = None
            for i, lv in enumerate(LEVELS):
                A, B = grays[i][first], grays[i][1 - first]
                if axis == "x":
                    A, B = A.T, B.T
                min_ov = max(1, round(MIN_OVERLAP * min(A.shape[0], B.shape[0])))
                if prev is None:
                    s = max(1, round(SHIFT * min(A.shape[1], B.shape[1])))
                    found = _search(A, B, range(1, A.shape[0]), range(-s, s + 1), min_ov)
                else:
                    k = lv / LEVELS[i - 1]
                    r = int(k) + 1
                    at, shift = round(prev[1] * k), round(prev[2] * k)
                    found = _search(A, B, range(at - r, at + r + 1), range(shift - r, shift + r + 1), min_ov)
                if found is None:
                    break
                prev = found
            else:
                k = LEVELS[-1] / big
                at, shift = round(prev[1] / k), round(prev[2] / k)
                if best is None or prev[0] < best["err"]:
                    best = {"first": first, "axis": axis, "at": at, "shift": shift, "err": round(prev[0], 1)}
    if best is None:
        raise NoJoin("these two images do not overlap: no way to lay one beside the other")
    sa, sb = sizes[best["first"]], sizes[1 - best["first"]]
    best["size"] = list(_frame(sa, sb, best["axis"], best["at"], best["shift"])[0])
    return best


def _frame(sa, sb, axis: str, at: int, shift: int):
    """(the joined size, A's place, B's place), for parts of sizes sa and sb."""
    if axis == "x":
        (w, h), pa, pb = _frame((sa[1], sa[0]), (sb[1], sb[0]), "y", at, shift)
        return (h, w), (pa[1], pa[0]), (pb[1], pb[0])
    x0 = min(0, shift)
    w = max(sa[0], shift + sb[0]) - x0
    h = max(sa[1], at + sb[1])
    return (w, h), (-x0, 0), (shift - x0, at)


def joined(a: str, b: str, p: dict, scale: float = 1.0) -> Image.Image:
    """The parts laid out as planned, times `scale`, blended across the
    overlap: the first part fades into the second from the overlap's start
    to its end."""
    parts = [load(x, scale, "RGB") for x in (a, b)]
    A, B = parts[p["first"]], parts[1 - p["first"]]
    at, shift = round(p["at"] * scale), round(p["shift"] * scale)
    (w, h), pa, pb = _frame(A.size, B.size, p["axis"], at, shift)
    ca, cb = Image.new("RGB", (w, h), "white"), Image.new("RGB", (w, h), "white")
    ca.paste(A, pa)
    cb.paste(B, pb)
    ma, mb = Image.new("L", (w, h), 0), Image.new("L", (w, h), 0)
    ma.paste(255, (*pa, pa[0] + A.size[0], pa[1] + A.size[1]))
    mb.paste(255, (*pb, pb[0] + B.size[0], pb[1] + B.size[1]))
    y = p["axis"] == "y"
    length = h if y else w
    start = pb[1] if y else pb[0]  # where the second part begins along the join
    end = (pa[1] + A.size[1]) if y else (pa[0] + A.size[0])  # where the first one ends
    ramp = [
        255 if i < start else 0 if i >= end else round(255 * (end - i) / max(1, end - start)) for i in range(length)
    ]
    line = Image.new("L", (1, length) if y else (length, 1))
    line.putdata(ramp)
    ramp_im = line.resize((w, h), Image.Resampling.NEAREST)
    # both parts there: the ramp; only the first: it; only the second (or neither): the second
    mask = ImageChops.add(ImageChops.multiply(ramp_im, mb), ImageChops.multiply(ImageChops.invert(mb), ma))
    return Image.composite(ca, cb, mask)
