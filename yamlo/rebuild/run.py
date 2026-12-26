"""rebuild.pyz: make the library again from its records and its sources.

  python3 rebuild.pyz --from <downloads> [--from <more>] --to <empty folder>

The records are the folders beside the script (or --records). Files of the
source folders are known by their audio, whatever they are called. Each
track of the library is made again: its audio from the source, everything
around it (tags, covers) from the record; one that was cut from a disc image
or converted is cut or converted again and checked. Names, folders and dates
are as they were, so the databases of the tagger and the music server fit.

Nothing is written to the source folders. A file already in place is left,
so the script can be stopped, and run again when more sources are there. At
the end <to>/rebuild-report.tsv says for every file what became of it, and
the folders the missing ones came from are listed.

It needs Python 3.12; flac and ffmpeg when something has to be cut or
converted (wavpack for WavPack).
"""

import argparse
import gzip
import hashlib
import json
import os
import re
import shutil
import sys
import threading
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ..normalise import pcm
from ..text import AUDIO_EXTS, SKIP_DIRS, ext_of
from . import parts

CHUNK = 8 << 20
NEAR = 1.0  # seconds a track of another rip may differ
REPORT, WORK = "rebuild-report.tsv", ".rebuild-work"
LOSSLESS_OUT = {"flac", "wv", "wav"}  # what can be encoded here
INDEX = re.compile(r"^\s*INDEX\s+0?1\s+(\d+):(\d\d):(\d\d)", re.M | re.I)


class Records:
    def __init__(self, root: Path):
        self.root = root
        if not (root / "albums").is_dir():
            sys.exit(f"no records in {root}: give their folder with --records")

    def folders(self, only: list[str]):
        for p in sorted((self.root / "albums").glob("*.json.gz")):
            rec = json.loads(gzip.decompress(p.read_bytes()).decode("utf-8", "surrogateescape"))
            if rec["version"] != 1:
                sys.exit(f"{p.name}: made by a newer yamlo; take the script beside it")
            if not only or any(o.casefold() in rec["folder"].casefold() for o in only):
                yield rec

    def blob(self, sha: str) -> bytes:
        return (self.root / "blobs" / sha[:2] / sha).read_bytes()


class Memory:
    """The keys that took a decode, kept between runs: a source that did not
    change is not decoded again."""

    def __init__(self, path: Path):
        self.path, self.keys, self.lock = path, {}, threading.Lock()
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                stamp, _, key = line.rpartition("\t")
                self.keys[stamp] = key
        except (OSError, UnicodeError):
            pass

    def key(self, path: str, read) -> str:
        st = os.stat(path)
        stamp = json.dumps([read.__name__, os.path.abspath(path), st.st_size, st.st_mtime_ns])
        if stamp not in self.keys:
            self.keys[stamp] = key = read(path)
            if key:  # what could not be read is tried again
                self._write(f"{stamp}\t{key}\n")
        return self.keys[stamp]

    def _write(self, line: str) -> None:
        with self.lock:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with open(self.path, "a", encoding="utf-8") as fh:
                    fh.write(line)
            except OSError:
                pass  # it is only slower


def memory() -> Memory:
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    return Memory(Path(base) / "yamlo-rebuild.tsv")


class Sources:
    """The files of the source folders, each looked into only as far as needed."""

    def __init__(self, roots: list[Path], jobs: int):
        self.jobs, self.audio, self.by_name, self.memory = jobs, [], defaultdict(list), memory()
        for root in roots:
            for dp, dns, fns in os.walk(root):
                dns[:] = sorted(d for d in dns if d not in SKIP_DIRS and not d.startswith("."))
                for n in sorted(fns):
                    p = os.path.join(dp, n)
                    if n.startswith("._") or os.path.islink(p):
                        continue
                    self.by_name[n].append(p)
                    if ext_of(n) in AUDIO_EXTS and os.path.getsize(p):
                        self.audio.append(p)
        self.found: dict[str, str] = {}
        self.read: set[str] = set()

    def _key(self, path: str) -> str:
        return self.memory.key(path, _key) if ext_of(path) in parts.DECODED else _key(path)

    def look(self, paths) -> None:
        paths = [p for p in paths if p not in self.read]
        self.read.update(paths)
        with ThreadPoolExecutor(self.jobs) as ex:
            for p, k in zip(paths, ex.map(self._key, paths), strict=True):
                if k:
                    self.found.setdefault(k, p)

    def find(self, wanted: dict[str, set[int]], names: set[str]) -> None:
        """Look for the audio of `wanted` ({key: the sizes of its audio}): the
        cheap files first, those that must be decoded last."""
        self.look(p for p in self.audio if ext_of(p) == "flac")
        sizes = {n for k, v in wanted.items() if k not in self.found for n in v}
        rest = [p for p in self.audio if p not in self.read]
        self.look(p for p in rest if os.path.basename(p) in names or _audio_size(p) in sizes)
        for exts in (parts.DECODED, {"m4a", "alac", "mp4"}):  # the same audio in another format
            if any(k.startswith("pcm:") and k not in self.found for k in wanted):
                self.look(p for p in rest if ext_of(p) in exts and p not in self.read)
                if exts is not parts.DECODED:
                    self._decoded([p for p in rest if ext_of(p) in exts])

    def _decoded(self, paths: list[str]) -> None:
        with ThreadPoolExecutor(self.jobs) as ex:
            for p, k in zip(paths, ex.map(lambda p: self.memory.key(p, _decoded_key), paths), strict=True):
                if k:
                    self.found.setdefault(k, p)


def _key(path: str) -> str:
    try:
        return parts.key(path)
    except Exception:  # noqa: BLE001 -- a damaged source is no source
        return ""


def _decoded_key(path: str) -> str:
    try:
        return "pcm:" + parts.pcm_md5(path)
    except Exception:  # noqa: BLE001 -- AAC, or damaged
        return ""


def _audio_size(path: str) -> int:
    a, b = parts.span(path)
    return b - a


# --- one file ---------------------------------------------------------------------------------


def _copy(src: str, start: int, end: int, out) -> None:
    with open(src, "rb") as fh:
        fh.seek(start)
        left = end - start
        while left > 0:
            b = fh.read(min(left, CHUNK))
            if not b:
                raise OSError("the source ended early")
            out.write(b)
            left -= len(b)


def assemble(f: dict, src: str, target: Path, records: Records) -> str:
    """The library's file with the audio of `src`, a file of the same format.
    Says whether it is the file as it was."""
    head, tail = parts.unpack(f["head"], records.blob), parts.unpack(f["tail"], records.blob)
    start, end = parts.span(src)
    same = end - start == f["audio"]
    if ext_of(src) == "flac":
        blocks, _ = parts.flac_blocks(head, parts.id3_size(head))  # some have an ID3 tag in front
        info = parts.flac_head(src)[1][0]
        if blocks[0] != info or not same:
            # other frames for the same audio: their own header, no old seek points
            same, kept = False, [b for b in blocks[1:] if b[0] != parts.SEEKTABLE]
            head = parts.flac_join([info, *kept])
    elif ext_of(src) in ("m4a", "m4b", "mp4", "alac", "wav") and not same:
        raise ValueError("another length of the audio")
    tmp = target.with_name(target.name + ".part")
    tmp.parent.mkdir(parents=True, exist_ok=True)
    with open(tmp, "wb") as out:
        out.write(head)
        _copy(src, start, end, out)
        out.write(tail)
    os.utime(tmp, ns=(f["mtime"], f["mtime"]))
    os.replace(tmp, target)
    return "as it was" if same and target.stat().st_size == f["size"] else "same audio, encoded again"


def _codec(name: str) -> str:
    ext = ext_of(name)
    if ext not in LOSSLESS_OUT:
        raise ValueError(f"no encoder for .{ext}")
    return ext


def encoded(f: dict, raw: str, spec: tuple[int, int, int], s0: int, s1: int, target: Path, records, work: Path) -> str:
    """Samples [s0, s1) of a decoded source as the library's file."""
    codec, want = _codec(f["name"]), f["key"].partition(":")[2]
    frame = spec[1] * spec[2] // 8
    if pcm.md5_range(raw, s0 * frame, s1 * frame) != want:
        raise ValueError("other audio there")
    own = work / f"{target.stem[:40]}-{abs(hash(str(target)))}"
    own.mkdir(parents=True, exist_ok=True)
    try:
        new = str(own / f"new.{codec}")
        pcm.encode_track(codec, raw, *spec, s0, s1, new, str(own))
        pcm.check_track(codec, new, want, s1 - s0, str(own))
        return assemble(f, new, target, records)
    finally:
        shutil.rmtree(own, ignore_errors=True)


def cue_starts(image: str, rate: int) -> list[int]:
    """Where the tracks of an image begin by the cue sheet beside it."""
    folder = os.path.dirname(image)
    stem = os.path.splitext(os.path.basename(image))[0]
    cues = [n for n in sorted(os.listdir(folder)) if n.lower().endswith(".cue")]
    cues.sort(key=lambda n: not n.startswith(stem))
    for n in cues[:1]:
        text = Path(folder, n).read_bytes().decode("latin-1")
        at = [(int(m) * 60 + int(s)) * rate + int(f) * rate // 75 for m, s, f in INDEX.findall(text)]
        return [0, *at[1:]] if at else []
    return []


def cut_image(image: str, jobs: list[tuple[dict, Path]], records: Records, work: Path) -> dict[str, str]:
    """All tracks wanted of one disc image: {target: what became of it}."""
    if ext_of(image) in ("mp3", "mp2"):
        return cut_mp3(image, jobs, records)
    out, raw = {}, str(work / "image.raw")
    try:
        rate, ch, bits, frames, _ = pcm.decode_raw(image, raw)
        cue = cue_starts(image, rate)
        frame = ch * bits // 8
        for f, target in jobs:
            n, tried = f.get("samples") or 0, "other audio there"
            starts = [f["cut"]["start"]] + cue[f["cut"]["nth"] : f["cut"]["nth"] + 1]
            for s0 in dict.fromkeys(s for s in starts if s is not None):
                last = f["cut"]["nth"] == f["cut"]["of"] - 1
                ends = [s0 + n] if n else [frames] if last else cue[f["cut"]["nth"] + 1 : f["cut"]["nth"] + 2]
                for s1 in ends:
                    if s1 * frame > os.path.getsize(raw):
                        continue
                    try:
                        out[str(target)] = "cut again: " + encoded(
                            f, raw, (rate, ch, bits), s0, s1, target, records, work
                        )
                    except (ValueError, RuntimeError, OSError) as e:
                        tried = str(e)
                if str(target) in out:
                    break
            else:
                out[str(target)] = f"NOT MADE: {tried}"
    except (RuntimeError, OSError, ValueError) as e:
        out |= {str(t): f"NOT MADE: {e}" for _, t in jobs if str(t) not in out}
    finally:
        if os.path.exists(raw):
            os.unlink(raw)
    return out


def cut_mp3(image: str, jobs, records: Records) -> dict[str, str]:
    """The tracks of an MP3 image: whole frames; `start` counts their bytes."""
    out = {}
    data = Path(image).read_bytes()
    try:
        first = pcm.mp3_frames(data)[0][0][0]
    except RuntimeError as e:
        return {str(t): f"NOT MADE: {e}" for _, t in jobs}
    for f, target in jobs:
        start = first + (f["cut"]["start"] or 0)
        audio = data[start : start + f["audio"]]
        if f["cut"]["start"] is None or "mpeg:" + hashlib.md5(audio).hexdigest() != f["key"]:
            out[str(target)] = "NOT MADE: other audio there"
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".part")
        tmp.write_bytes(parts.unpack(f["head"], records.blob) + audio + parts.unpack(f["tail"], records.blob))
        os.utime(tmp, ns=(f["mtime"], f["mtime"]))
        os.replace(tmp, target)
        out[str(target)] = "cut again: as it was"
    return out


# --- another rip of the same album ----------------------------------------------------------


def seconds(path: str) -> float:
    if ext_of(path) == "flac":
        try:
            i = parts.flac_info(path)
            return i["samples"] / max(1, i["rate"])
        except (ValueError, OSError):
            return 0.0
    import mutagen

    try:
        return float(mutagen.File(path).info.length)
    except Exception:  # noqa: BLE001
        return 0.0


def other_rips(groups: dict[str, list[dict]], src: Sources) -> dict[str, dict[str, str]]:
    """{folder of missing tracks: {name: source file}}: a source folder with
    the same number of FLACs (or MP3s), each within a second, in order."""
    folders = defaultdict(list)
    for p in src.audio:
        if ext_of(p) in ("flac", "mp3"):
            folders[os.path.dirname(p), ext_of(p)].append(p)
    lengths: dict[tuple, list[float]] = {}
    out = {}
    for name, files in groups.items():
        files = sorted(files, key=lambda f: f["name"])
        exts = {ext_of(f["name"]) for f in files}
        if len(exts) != 1 or not exts <= {"flac", "mp3"} or not all(f.get("seconds") for f in files):
            continue
        for k, paths in folders.items():
            if k[1] not in exts or len(paths) != len(files) or len(files) < 3:
                continue
            if k not in lengths:
                lengths[k] = [seconds(p) for p in paths]
            if all(abs(f["seconds"] - n) <= NEAR for f, n in zip(files, lengths[k], strict=True)):
                out[name] = {f["name"]: p for f, p in zip(files, paths, strict=True)}
                break
    return out


# --- all of it --------------------------------------------------------------------------------


def rebuild(records: Records, roots: list[Path], to: Path, only=(), jobs: int = 4, dry: bool = False,
            say=print) -> Counter:  # fmt: skip
    work = to / WORK
    rows: dict[str, tuple[str, str]] = {}  # target -> (what became of it, its source)
    todo: list[tuple[dict, Path]] = []
    others: list[tuple[dict, Path]] = []
    for rec in records.folders(list(only)):
        for f in rec["files"]:
            target = to / rec["folder"] / f["name"]
            if target.exists() and (target.stat().st_size == f["size"] or f.get("key")):
                rows[str(target)] = ("there already", "")
            else:
                (todo if f.get("key") else others).append((f, target))
    say(f"{len(todo)} tracks and {len(others)} other files to make; {len(rows)} are there already")
    wanted: dict[str, set[int]] = defaultdict(set)
    names = set()
    for f, _ in todo:
        wanted[f["key"]].add(f["audio"])
        if f.get("cut"):
            names.add(os.path.basename(f.get("from", "")))
            if f["cut"]["image"]:
                wanted[f["cut"]["image"]].add(-1)
    src = Sources(roots, jobs)
    say(f"looking into {len(src.audio)} audio files of the sources")
    src.find(wanted, names)

    plain, convert, images, missing = [], defaultdict(list), defaultdict(list), []
    for f, target in todo:
        p, c = src.found.get(f["key"]), f.get("cut")
        if p and (ext_of(p) == ext_of(f["name"]) or not f["key"].startswith("pcm:")):
            plain.append((f, target, p))
        elif p and ext_of(f["name"]) in LOSSLESS_OUT:
            convert[p].append((f, target))
        elif c and (image := src.found.get(c["image"]) or _by_name(src, f)):
            images[image].append((f, target))
        else:
            missing.append((f, target))
    if dry:
        rows.update({str(t): ("would copy", p) for _, t, p in plain})
        for what, group in (("would convert", convert), ("would cut", images)):
            rows.update({str(t): (what, p) for p, js in group.items() for _, t in js})
    else:
        work.mkdir(parents=True, exist_ok=True)

        def put(job):
            f, target, p = job
            try:
                return target, assemble(f, p, target, records), p
            except (OSError, ValueError) as e:
                return target, f"NOT MADE: {e}", p

        with ThreadPoolExecutor(jobs) as ex:
            for n, (target, what, p) in enumerate(ex.map(put, plain), 1):
                rows[str(target)] = (what, p)
                if n % 500 == 0:
                    say(f"  {n} of {len(plain)} tracks copied")
        for p, js in convert.items():
            raw = str(work / "convert.raw")
            for f, target in js:
                try:
                    rate, ch, bits, frames, _ = pcm.decode_raw(p, raw)
                    what = "converted again: " + encoded(f, raw, (rate, ch, bits), 0, frames, target, records, work)
                except (OSError, ValueError, RuntimeError) as e:
                    what = f"NOT MADE: {e}"
                rows[str(target)] = (what, p)
            if os.path.exists(raw):
                os.unlink(raw)
        for n, (p, js) in enumerate(sorted(images.items()), 1):
            say(f"  disc image {n} of {len(images)}: {os.path.basename(p)}")
            rows.update({t: (what, p) for t, what in cut_image(p, js, records, work).items()})

    groups = defaultdict(list)
    where = {}
    for f, target in missing:
        groups[str(target.parent)].append({**f, "name": target.name})
        where[str(target)] = f
    rips = other_rips(groups, src)
    for folder, found in rips.items():
        for name, p in found.items():
            target = Path(folder, name)
            what = "would take ANOTHER RIP" if dry else "ANOTHER RIP, check it"
            if not dry:
                try:
                    assemble(where[str(target)], p, target, records)
                except (OSError, ValueError) as e:
                    what = f"NOT MADE: {e}"
            rows[str(target)] = (what, p)
    lost = Counter()
    for f, target in missing:
        if str(target) not in rows:
            rows[str(target)] = ("NOT FOUND", f.get("from", ""))
            lost[os.path.dirname(f.get("from", "")) or "(not known)"] += 1
    for f, target in others:
        if "blob" in f:
            if not dry:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(records.blob(f["blob"]))
            what, p = "would write" if dry else "as it was", ""
        else:
            p = next((p for p in src.by_name.get(target.name, ()) if os.path.getsize(p) == f["size"]), "")
            what = ("would copy" if dry else "as it was") if p else "NOT FOUND"
            if p and not dry:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(p, target)
        if not dry and what == "as it was":
            os.utime(target, ns=(f["mtime"], f["mtime"]))
        rows[str(target)] = (what, p)
    shutil.rmtree(work, ignore_errors=True)
    if not dry:
        to.mkdir(parents=True, exist_ok=True)
        with open(to / REPORT, "w", encoding="utf-8", errors="surrogateescape") as fh:
            fh.write("file\tresult\tsource\n")
            for t in sorted(rows):
                fh.write("\t".join((os.path.relpath(t, to), *rows[t])) + "\n")
    counts = Counter(what if not what.startswith("NOT MADE") else "NOT MADE" for what, _ in rows.values())
    for what, n in counts.most_common():
        say(f"{n:7d}  {what}")
    if lost:
        say("\nThe missing tracks came from:")
        for folder, n in sorted(lost.items()):
            say(f"  {n:4d}  {folder}")
    return counts


def _by_name(src: Sources, f: dict) -> str:
    """The image by its name: where the split log has no hash of it."""
    if f["cut"]["image"]:
        return ""
    return next(iter(src.by_name.get(os.path.basename(f.get("from", "")), ())), "")


def main() -> None:
    beside = Path(sys.argv[0]).resolve().parent
    a = argparse.ArgumentParser(prog="rebuild.pyz", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)  # fmt: skip
    a.add_argument("--from", dest="roots", action="append", required=True, type=Path, help="a folder with sources")
    a.add_argument("--to", required=True, type=Path, help="where the library is made")
    a.add_argument("--records", type=Path, default=beside, help="the records (default: beside the script)")
    a.add_argument("--only", action="append", default=[], help="only album folders with this in their path")
    a.add_argument("--dry-run", action="store_true", help="say what would be made, write nothing")
    a.add_argument("--jobs", type=int, default=4, help="files read at once (default 4)")
    o = a.parse_args()
    for root in o.roots:
        if not root.is_dir():
            sys.exit(f"not a folder: {root}")
        if o.to.resolve() == root.resolve() or root.resolve() in o.to.resolve().parents:
            sys.exit("--to must not be inside a source folder")
    counts = rebuild(Records(o.records), o.roots, o.to, o.only, max(1, o.jobs), o.dry_run)
    if not o.dry_run:
        print(f"\nEvery file: {o.to / REPORT}")
    sys.exit(1 if any(k.startswith("NOT") for k in counts) else 0)
