"""Which release a whole-disc rip is, without beets.

The evidence, in turn: each disc's table of contents (the rip log's, else the
cue's) as a MusicBrainz Disc ID; the barcodes in the cues; then, when that
leaves none or several, the scans (barcodes and catalogue numbers on them).
Each release found is laid over the discs (`parts.lay`), and one is taken by
itself only when it is sure:
- it is the only one left whose track lengths fit every disc, and the Disc ID
  of a disc, a barcode or a catalogue number names it; or
- it is the only release that the exact Disc ID of every disc names. Its
  listed lengths may then be off: the disc is that one all the same.
A catalogue number or barcode in the folder's own name settles which of
several that fit it is, and one that the release does not have says that it
is another pressing. Anything not sure waits for a person.
"""

import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from difflib import SequenceMatcher

from ..identify.stages import ScanOptions, scan
from ..identify.toc import CATALOG, from_sectors, log_tocs, norm, valid_barcode
from ..net import NetError
from ..text import SKIP_DIRS, decode_text, ext_of
from .parts import FRAMES, Part, Release, lay

MAX_FETCHED = 30  # releases of one rip looked at in full
BARCODE_MAX = 25  # what one search answers at most: there may be more
NUMBER_MIN = 5  # letters and digits, for a number in a folder's name to count


@dataclass
class Match:
    release: dict | None = None  # the release taken, when it is sure
    places: list[tuple[int, int]] = field(default_factory=list)  # parts.lay, for that release
    fits: list[str] = field(default_factory=list)  # the release ids whose lengths fit
    found: list[str] = field(default_factory=list)  # every release id the evidence names
    evidence: list[str] = field(default_factory=list)
    why: str = ""  # why none was taken


def _offsets(toc: str) -> tuple[list[int], int]:
    n = [int(x) for x in toc.split()]
    return n[3:], n[2]


def _same_disc(toc: str, part: Part) -> bool:
    """A log's table of contents is this part's: as many tracks, each as
    long to a second."""
    at, out = _offsets(toc)
    lengths = [(b - a) / FRAMES for a, b in zip(at, at[1:] + [out], strict=True)]
    # the last one is left out: a data track after it, or a gap, moves its end
    return len(at) == len(part.seconds) and all(
        abs(a - b) <= 1 for a, b in zip(lengths[:-1], part.seconds[:-1], strict=True)
    )


def _files(unit: str, ext: str) -> list[str]:
    out = []
    for dp, dns, fns in os.walk(unit):
        dns[:] = sorted(d for d in dns if d not in SKIP_DIRS and not d.startswith((".", "@")))
        out += [os.path.join(dp, f) for f in sorted(fns) if ext_of(f) == ext and not f.startswith(".")]
    return out


def tocs(rel: Release) -> list[list[tuple[str, tuple[str, str]]]]:
    """Per part [(what says so, (Disc ID, table of contents))]: the rip logs'
    first, then the cue's own."""
    logs = [(os.path.basename(p), t) for p in _files(rel.unit, "log") for t in log_tocs(p)]
    out = []
    for p in rel.parts:
        mine = [(f"log {n}", t) for n, t in logs if _same_disc(t[1], p)]
        if p.image and p.starts and p.rate == 44100 and len(p.starts) > 1:
            mine.append((f"cue of {p.files[0]}", from_sectors(p.starts, round(p.duration * FRAMES) - 1)))
        out.append(mine)
    return out


def _barcodes(unit: str) -> list[str]:
    out = []
    for path in _files(unit, "cue"):
        try:
            with open(path, "rb") as fh:
                m = CATALOG.search(decode_text(fh.read(1 << 20))[0])
        except OSError:
            continue
        if m and valid_barcode(m.group(1)):
            out.append(m.group(1))
    return list(dict.fromkeys(out))


def numbers(rel: dict) -> set[str]:
    """The release's catalogue numbers and barcode, letters and digits only."""
    said = [li.get("catalog-number") for li in rel.get("label-info") or []] + [rel.get("barcode")]
    return {n for n in (norm(x or "") for x in said) if len(n) >= NUMBER_MIN and n != norm("[none]")}


def named_by(folder: str, rel: dict) -> bool:
    """A number of the release stands in the folder's name."""
    words = {norm(w) for w in re.split(r"[()\[\],;]", os.path.basename(folder))}
    text = norm(os.path.basename(folder))
    return any(n in words or (len(n) > 6 and n in text) for n in numbers(rel))


def denied_by(folder: str, rel: dict) -> str:
    """The number in the folder's name when the release has numbers and none
    is like it (a typo apart): it is another pressing. "" when nothing
    speaks against the release."""
    theirs = numbers(rel)
    m = re.search(r"[\[(]([^\[\]()]*)[\])]\s*$", os.path.basename(folder))
    said = [w.strip() for w in m.group(1).split(",")] if m and theirs else []
    said = [w for w in said if len(norm(w)) >= NUMBER_MIN and sum(c.isdigit() for c in w) >= 3]
    for w in said:
        n = norm(w)
        if any(n in t or t in n or SequenceMatcher(None, n, t).ratio() >= 0.8 for t in theirs):
            return ""
    return said[-1] if said else ""


def match(rel: Release, mb, fetch: Callable[[str], dict], ocr=None, scans: ScanOptions | None = None) -> Match:
    """`mb`: identify.lookups.Lookups; `fetch`: a release id to the release
    with its media; `ocr`: None leaves the scans out."""
    m = Match()
    per_part, exact_all, exact_any = [], None, set()
    for said in tocs(rel):
        ids: set[str] = set()
        exact: set[str] = set()
        for what, (did, toc) in said:
            if exact:
                break  # the disc is known
            got, is_exact = mb.releases_for_toc(did, toc)
            m.evidence.append(f"{what}: disc {did} {'exact' if is_exact else 'fuzzy'} -> {len(got)}")
            if is_exact:
                exact |= got
            ids = ids or got
        per_part.append(exact or ids)
        exact_all = exact if exact_all is None else exact_all & exact
        exact_any |= exact
    named = [x for x in per_part if x]
    cands = set.intersection(*named) if named else set()
    apart = bool(named) and not cands
    if apart:
        m.evidence.append("the discs name no release together")
    cands = cands or set().union(*named)
    exact_all = exact_all or set()
    # what more than track lengths speaks for: a Disc ID, a barcode, a number
    proof = set() if apart else cands & exact_any
    many = False  # releases were left unread: one of them may fit as well
    for bc in _barcodes(rel.unit):
        got = mb.releases_for_barcode(bc)
        m.evidence.append(f"barcode {bc} -> {len(got)}")
        many = many or len(got) >= BARCODE_MAX
        if got:
            cands = (cands & got) or (cands or got)
            proof |= cands & got

    releases: dict[str, dict] = {}
    errors: list[str] = []

    def full(rid: str) -> dict | None:
        nonlocal many
        if rid not in releases and len(releases) >= MAX_FETCHED:
            many = True
        elif rid not in releases:
            try:
                releases[rid] = fetch(rid)
            except NetError as e:
                errors.append(str(e))
        return releases.get(rid)

    def fitting(ids) -> list[str]:
        out = []
        for rid in sorted(ids):
            r = full(rid)
            if r is not None and not isinstance(lay(rel.parts, r), str):
                out.append(rid)
        return out

    m.found = sorted(cands)
    m.fits = fitting(cands)
    by_name = [i for i in m.fits if named_by(rel.unit, releases[i])]
    if len(by_name) == 1:
        m.evidence.append(f"the folder's name has the number of {by_name[0][:8]}")
        m.fits, proof = by_name, proof | set(by_name)
    lone = next(iter(exact_all)) if len(exact_all) == 1 else ""
    settled = (len(m.fits) == 1 and m.fits[0] in proof) or (not m.fits and lone)
    if not settled and ocr is not None:
        ids, how, said = scan(rel.unit, m.fits or m.found, "", mb, ocr, scans or ScanOptions(), rel.tracks)
        if said:
            m.evidence.append("scan: " + "; ".join(said))
        if how in ("exact", "catno"):
            m.found = m.found or sorted(ids)
            better = fitting(ids)
            if better:
                m.fits, proof = better, proof | set(better)
    if errors:
        m.why = f"MusicBrainz did not answer ({errors[0]})"
        return m
    if many:
        m.why = "too many releases have this disc or barcode to look at each"
        return m
    one = m.fits[0] if len(m.fits) == 1 and m.fits[0] in proof else lone if not m.fits else ""
    other = denied_by(rel.unit, full(one)) if one and full(one) else ""
    if other:
        m.why = f"the folder says {other}, the release its discs name has another number"
        return m
    if len(m.fits) == 1 and one:
        r = releases[one]
        m.release, m.places = r, lay(rel.parts, r)
        return m
    if not m.fits and lone:
        r = full(lone)
        places = lay(rel.parts, r, lengths=False) if r is not None else "not read"
        if not isinstance(places, str):
            m.evidence.append("the Disc ID is exact; the release's listed lengths are off")
            m.release, m.places = r, places
            return m
    if not m.found:
        m.why = "no release found by its logs, cues or scans"
    elif not m.fits:
        m.why = f"{len(m.found)} release{'s' if len(m.found) > 1 else ''} found, none with these tracks"
    elif len(m.fits) > 1:
        m.why = f"{len(m.fits)} releases fit it equally"
    else:
        m.why = "one release fits, but only by its lengths"
    return m
