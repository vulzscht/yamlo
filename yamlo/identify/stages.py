"""Stage 1 (logs, cues, track lengths) and stage 2 (scans), per album folder.

Results go to TSV files under a work dir, one row per folder, resumable:
  identify.tsv    folder, count, candidate release ids, exact|fuzzy, evidence
  identify2.tsv   the same columns after the scans, plus "yes" when they
                  changed the candidates
"""

import csv
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from ..text import AUDIO_EXTS, ext_of, junk_name
from . import scans
from .lookups import Lookups
from .scans import Ocr, ocr_passes, scan_images, text_barcodes, text_catnos, zbar
from .toc import FOLD, cue_info, log_tocs, norm, same_barcode, tracks_toc, valid_barcode

# CD1, Disc 2, диск 3, and Roman ones: CD I, CD II
DISC_DIR = re.compile(r"^\s*[\[(]?\s*(cd|disc|disk|диск)\s*[-_.]?\s*(\d+|[ivx]{1,4}\b)", re.I)


@dataclass
class ScanOptions:
    max_images: int = 40  # images read per folder
    max_ocr: int = 60  # tesseract runs per folder
    max_catnos: int = 12  # catalogue numbers searched per folder
    max_check: int = 25  # candidates checked against the scans
    workers: int = 3  # folders at a time
    ocr_lang: str = "eng"  # catalogue numbers are Latin


def empty_audio(unit: str) -> tuple[int, int]:
    """(0-byte audio files, audio files) under a folder: an unfinished
    download is not imported."""
    n = z = 0
    for dp, _, fns in os.walk(unit):
        for f in fns:
            if ext_of(f) in AUDIO_EXTS and not junk_name(f):
                n += 1
                try:
                    z += os.path.getsize(os.path.join(dp, f)) == 0
                except OSError:
                    pass
    return z, n


def discs_of(unit: str) -> list[tuple[str, list[str], list[str]]]:
    """[(disc folder, audio files, other files)]: the unit itself, or its
    disc subfolders."""
    out = []
    subs = sorted(d for d in os.listdir(unit) if os.path.isdir(os.path.join(unit, d)) and DISC_DIR.match(d))
    for d in [os.path.join(unit, s) for s in subs] or [unit]:
        audio, other = [], []
        for dp, dns, fns in os.walk(d):
            dns[:] = [x for x in dns if not x.startswith((".", "@")) and not DISC_DIR.match(x)]
            for f in fns:
                p = os.path.join(dp, f)
                if f.startswith(".") or junk_name(f):
                    continue
                (audio if ext_of(f) in AUDIO_EXTS and dp == d else other).append(p)
        if audio:
            out.append((d, audio, other))
    return out


def identify(unit: str, mb: Lookups) -> tuple[list[str], list[str], bool]:
    """Stage 1: (candidate release ids, evidence, exact). Exact when a Disc
    ID matched exactly or a valid barcode was found."""
    evidence, per_disc, barcodes, exact_any = [], [], set(), False
    for d, audio, other in discs_of(unit):
        sets = []
        for lg in sorted(f for f in other if f.lower().endswith(".log")):
            for did, toc in log_tocs(lg):
                rel, exact = mb.releases_for_toc(did, toc)
                evidence.append(f"log {os.path.basename(lg)}: disc {did} {'exact' if exact else 'fuzzy'} -> {len(rel)}")
                if rel:
                    sets.append(rel)
                    exact_any |= exact
        for cue in sorted(f for f in other + audio if f.lower().endswith(".cue")):
            bc, toc = cue_info(cue, audio)
            if bc and valid_barcode(bc):
                barcodes.add(bc)
            elif bc:
                evidence.append(f"barcode {bc} in {os.path.basename(cue)}: not a valid EAN/UPC, ignored")
            if toc and not sets:
                rel, exact = mb.releases_for_toc(*toc)
                evidence.append(
                    f"cue {os.path.basename(cue)}: disc {toc[0]} {'exact' if exact else 'fuzzy'} -> {len(rel)}"
                )
                if rel:
                    sets.append(rel)
                    exact_any |= exact
        if not sets:
            t = tracks_toc(audio)
            if t:
                rel, exact = mb.releases_for_toc(*t)
                evidence.append(
                    f"tracks of {os.path.basename(d)}: disc {t[0]} {'exact' if exact else 'fuzzy'} -> {len(rel)}"
                )
                if rel:
                    sets.append(rel)
                    exact_any |= exact
        if sets:
            per_disc.append(set.intersection(*sets) or set.union(*sets))
    cands = set.intersection(*per_disc) if per_disc else set()
    for bc in sorted(barcodes):
        rel = mb.releases_for_barcode(bc)
        evidence.append(f"barcode {bc} -> {len(rel)}")
        if rel:
            cands = (cands & rel) or (rel if not cands else cands)
            exact_any = True
    return sorted(cands), evidence, exact_any and bool(cands)


def scan(unit: str, cands: list[str], how: str, mb: Lookups, ocr: Ocr, opts: ScanOptions, tracks: int | None = None):
    """Stage 2 for one folder: (candidates, how, evidence). `tracks`: how many
    it has, when that is not its number of audio files (disc images)."""
    images, empty = scan_images(unit, opts.max_images)
    if not images:
        return cands, how, [f"scans: {empty} images, all empty"] if empty else []
    ev = [f"scans: {len(images)} images" + (f" ({empty} empty left out)" if empty else "")]
    barcodes: set[str] = set()
    for img in images:
        for c in zbar(img):
            if c not in barcodes:
                ev.append(f"zbar {c} on {os.path.basename(img)}")
            barcodes.add(c)

    if not cands:
        # no candidates: search by barcode, then by catalogue numbers
        texts = None
        if not barcodes:
            texts = [t for _, _, t in ocr_passes(images, ocr, len(images))]
            for t in texts:
                barcodes |= text_barcodes(t)
            if barcodes:
                ev.append("ocr barcode " + " ".join(sorted(barcodes)))
        rel: set[str] = set()
        for bc in sorted(barcodes):
            r = mb.releases_for_barcode(bc)
            ev.append(f"barcode {bc} -> {len(r)}")
            rel |= r
        if rel:
            cands, how = sorted(rel), "exact"
        else:
            if texts is None:
                texts = [t for _, _, t in ocr_passes(images, ocr, len(images))]
            count: dict[str, int] = {}
            for t in texts:
                for c in text_catnos(t):
                    count[c] = count.get(c, 0) + 1
            if tracks is None:
                tracks = sum(len(a) for _, a, _ in discs_of(unit))
            for c in sorted(count, key=lambda c: (-count[c], c))[: opts.max_catnos]:
                r = mb.releases_for_catno(c, tracks)
                if r:
                    ev.append(f"catno {c} -> {len(r)}")
                    rel |= r
            if rel:
                return sorted(rel), "catno", ev
            tried = f" ({len(count)} tokens tried)" if count else ""
            return cands, how, ev + [f"no barcode or catalogue number found{tried}"]

    if len(cands) > opts.max_check:
        return cands, how, ev + [f"{len(cands)} candidates, more than max_check"]
    info = {c: mb.release(c) for c in cands}
    hits = {c for c in cands if info[c][1] and any(same_barcode(info[c][1], b) for b in barcodes)}
    if hits:
        ev.append(f"scan barcode matches {len(hits)} of {len(cands)}")
    elif barcodes:
        ev.append(f"scan barcode matches none of {len(cands)}")
    pool = hits or set(cands)
    if len(pool) > 1 or not hits:
        # the candidates' catalogue numbers (5+ letters and digits) on the scans
        want = {c: {norm(n).translate(FOLD) for n in info[c][0] if len(norm(n)) >= 5} for c in pool}
        bars = {c: info[c][1] for c in pool if info[c][1]}
        if any(want.values()) or bars:
            seen: set[str] = set()
            for img, rot, t in ocr_passes(images, ocr, opts.max_ocr):
                lines = [norm(x).translate(FOLD) for x in t.splitlines()]
                lines.append("".join(lines))
                digits = text_barcodes(t)
                for c in pool:
                    found = [n for n in want[c] if any(n in x for x in lines)]
                    if found and c not in seen:
                        ev.append(f"catno of {c[:8]} on {os.path.basename(img)}" + (f" ({rot})" if rot else ""))
                        seen.add(c)
                    if c in bars and c not in seen and any(same_barcode(bars[c], b) for b in digits):
                        ev.append(f"barcode of {c[:8]} printed on {os.path.basename(img)}")
                        seen.add(c)
                if seen and rot == 0 and img == images[-1]:
                    break  # found upright: the turned passes are only for what is not
            if seen and seen != pool:
                ev.append(f"scans pick {len(seen)} of {len(pool)}")
            if seen:
                return sorted(seen), "exact", ev
    if hits:
        return sorted(hits), "exact", ev
    return cands, how, ev


def _read(path: str) -> dict[str, list[str]]:
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as fh:
        return {r[0]: r for r in csv.reader(fh, delimiter="\t") if r}


def run_stage1(folders: list[str], mb: Lookups, out_dir: str, redo: str = "") -> dict[str, list[str]]:
    """Stage 1 for each folder not yet in identify.tsv (or matching `redo`);
    returns every folder's row."""
    os.makedirs(out_dir, exist_ok=True)
    out = os.path.join(out_dir, "identify.tsv")
    rows = _read(out)
    with open(out, "a", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, delimiter="\t")
        for u in folders:
            if u in rows and not (redo and re.search(redo, u)):
                continue
            try:
                cands, ev, exact = identify(u, mb)
            except Exception as e:  # noqa: BLE001
                cands, ev, exact = [], [f"error: {type(e).__name__}"], False
            row = [u, len(cands), " ".join(cands), "exact" if exact else ("fuzzy" if cands else ""), " | ".join(ev)]
            w.writerow(row)
            fh.flush()
            rows[u] = [str(x) for x in row]
    return rows


def run_stage2(rows: list[list[str]], mb: Lookups, out_dir: str, opts: ScanOptions | None = None,
               scans_file: str = "identify2.tsv") -> dict[str, list[str]]:  # fmt: skip
    """Stage 2 over stage-1 rows, into identify2.tsv (resumable)."""
    opts = opts or ScanOptions()
    out = os.path.join(out_dir, scans_file)
    done = _read(out)
    todo = [r for r in rows if r[0] not in done]
    ocr = scans.Ocr(os.path.join(out_dir, "ocr"), opts.ocr_lang)
    lock = threading.Lock()

    def one(r: list[str]) -> None:
        folder, _n, ids, how, ev1 = (r + [""] * 5)[:5]
        cands = ids.split()
        z, total = empty_audio(folder)
        if z:
            new, how2, ev = [], "", [f"{z} of {total} audio files are empty: not imported"]
        elif len(cands) == 1 and how == "exact":
            new, how2, ev = cands, how, []
        else:
            try:
                new, how2, ev = scan(folder, cands, how, mb, ocr, opts)
            except Exception as e:  # noqa: BLE001
                new, how2, ev = cands, how, [f"scan error: {type(e).__name__}"]
        changed = sorted(new) != sorted(cands) or how2 != how
        evidence = " | ".join(x for x in [ev1, "scan: " + "; ".join(ev) if ev else ""] if x)
        row = [folder, len(new), " ".join(new), how2, evidence, "yes" if changed else ""]
        with lock:
            w.writerow(row)
            fh.flush()
            done[folder] = [str(x) for x in row]

    with open(out, "a", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, delimiter="\t")
        with ThreadPoolExecutor(opts.workers) as ex:
            list(ex.map(one, todo))
    return done
