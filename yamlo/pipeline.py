"""One artist folder through every step, in order:

  decode     ALAC beside FLAC goes first (twins, same folder), so a damaged
             ALAC never stops the run; then every audio file is decoded in
             full (decode.tsv). A file that fails stops the run unless the
             decode rules let it pass; accept_decode goes on with it listed.
  normalise  plan, apply, verify: disc images split in their own codec,
             TTA to FLAC, mis-decoded tags re-decoded; a failed op stops.
             The images move to <out>/normalise/originals/.
  twins      FLAC over ALAC again, after the split, across each album.
  manifest   the audio hash of every file, before anything moves.
  import     the tagger over the album folders, ten per run (its extras
             are swept when it exits); hard-linked folders are left out
             (linked.tsv).
  identify   rip logs, cues, track lengths, then the scans, for the
             folders the tagger did not take; the import of what that found.
  check      every moved file against the manifest, and as many files out
             as in (rule 14); any problem stops.
  extras     artwork, logs and cues the tagger left behind.
  torrents   every .torrent into the store.
  park       what the tagger did not take moves to the inbox, same path.
  tidy       empty folders go; redundant .torrent files are listed.

`plan=True` writes nothing under the music root: the steps that only read
(decode, the normalise plan, the album folders) run in full and the rest say
what they would do, into the output folder. A step that would stop the run
is recorded, and the plan goes on.

The run does not start, and stops between steps, when the volume has less
free space than the floor, or would have once the disc images are split
(rule 6). One artist runs at a time (a lock file in the work dir). Nothing
is deleted except ALAC twins and empty folders.
"""

import concurrent.futures as cf
import csv
import json
import os
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime

from . import decode as dec
from . import library_files as lf
from . import links
from .media import Counts, count_check, scramble_check
from .normalise import apply as norm_apply
from .normalise.plan import plan as norm_plan
from .text import AUDIO_EXTS, ext_of, junk_name
from .twins import remove_alac_twins

STEPS = ["decode", "normalise", "twins", "manifest", "import", "identify", "check", "extras", "torrents", "park",
         "tidy"]  # fmt: skip
BATCH = 10


class Stop(Exception):
    """A step failed: the run ends here, the status says why."""

    step = ""


class SpaceStop(Stop):
    """Under the free-space floor: nothing more runs until space is freed."""


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass
class Options:
    plan: bool = False
    start: str = "decode"
    accept_decode: bool = False
    # take what does not match as it is (an intake, or a test offline)
    as_is: bool = False
    # extra fields set on every imported item: {"wave_folder": "..."}
    sets: dict[str, str] = field(default_factory=dict)
    # the tagger's plugins; None: all of them (yamlo.beets.PLUGINS)
    plugins: list[str] | None = None
    # identify: at most this many candidate releases are tried
    max_candidates: int = 5
    identify: bool = True
    steal_lock: bool = False


def audio_count(folder: str) -> int:
    try:
        return sum(ext_of(f) in AUDIO_EXTS and not junk_name(f) and not f.startswith(".") for f in os.listdir(folder))
    except OSError:
        return 0


class Pipeline:
    def __init__(self, settings, folder: str, opts: Options | None = None, out: str | None = None,
                 say=print, lookups=None):  # fmt: skip
        self.s, self.opts, self.say_to = settings, opts or Options(), say
        root = str(settings.music_root) if settings.music_root else ""
        self.src = os.path.abspath(folder if os.path.isabs(folder) or not root else os.path.join(root, folder))
        self.share = root or os.path.dirname(self.src)
        self.artist = os.path.basename(self.src)
        work = str(settings.work_dir) if settings.work_dir else os.path.join(self.share, "_yamlo")
        self.out = os.path.abspath(out or os.path.join(work, self.artist))
        if self.opts.plan and (self.out + os.sep).startswith(self.share.rstrip(os.sep) + os.sep):
            raise SystemExit(f"--plan writes nothing under the music root: give an output folder outside {self.share}")
        self.bdir = os.path.join(self.out, "beets")
        self.moves = os.path.join(self.bdir, "moves.tsv")
        self.manifest_path = os.path.join(self.bdir, "manifest.tsv")
        self.lookups = lookups
        self.notes: list[str] = []
        self.stops: list[str] = []
        os.makedirs(self.bdir, exist_ok=True)
        self.log = open(os.path.join(self.out, f"run-{time.strftime('%Y%m%d-%H%M%S')}.log"), "a", encoding="utf-8")
        self._beets = None

    # ---- output

    def say(self, msg: str) -> None:
        line = f"[{now()}] {msg}"
        self.say_to(line)
        self.log.write(line + "\n")
        self.log.flush()

    def status(self, **fields) -> None:
        path = os.path.join(self.out, "status.json")
        cur = {}
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                cur = json.load(fh)
        cur.update(fields, artist=self.artist, plan=self.opts.plan, updated=now())
        with open(path + ".new", "w", encoding="utf-8") as fh:
            json.dump(cur, fh, ensure_ascii=False, indent=1)
        os.replace(path + ".new", path)

    # ---- checks

    def space(self, need: int = 0) -> int:
        st = os.statvfs(self.share)
        free = st.f_bavail * st.f_frsize
        if free - need < self.s.min_free_bytes:
            more = f", {need / 1e12:.2f} TB more needed" if need else ""
            raise SpaceStop(f"space: {free / 1e12:.2f} TB free{more}: under {self.s.min_free_bytes / 1e12:.1f} TB")
        return free

    def preflight(self):
        """(album folders, {folder: (hard-linked files, example)}); audio loose
        at the top of the artist folder beside album folders stops the run."""
        units, loose, linked = lf.album_units([self.src], ours=self.ours() if self.opts.plan else frozenset())
        if loose:
            raise Stop(f"audio loose at the top of {self.artist} beside album folders: move it into a folder")
        return units, linked

    def ours(self) -> set[tuple[int, int]]:
        """The inodes under the downloads folder that have another name, when
        this artist's folder holds any hard link at all."""
        down = str(self.s.downloads_dir or "")
        return links.shared(down) if down and os.path.isdir(down) and links.linked_audio(self.src) else set()

    def to_copy(self, ours, leave: set[str] = frozenset()) -> dict[str, int]:
        """{path: size} of the links into the downloads folder that something
        may write to later."""
        return {p: st.st_size for p, st in links.linked_audio(self.src).items()
                if links.inode(st) in ours and p not in leave}  # fmt: skip

    def copy_links(self, paths: dict[str, int]) -> None:
        if not paths:
            return
        with cf.ThreadPoolExecutor(self.s.workers) as ex:
            list(ex.map(links.own_copy, paths))
        self.say(f"links: {len(paths)} audio files shared with the downloads got their own copy,"
                 f" {sum(paths.values()) / 1e9:.2f} GB")  # fmt: skip

    @property
    def beets(self):
        if self._beets is None:
            self._beets = make_beets(self.s, self.share, self.opts.plugins)
        return self._beets

    def logs(self) -> dict[str, str]:
        return {"movelog": self.moves, "ambiguous": os.path.join(self.bdir, "ambiguous.tsv"),
                "doubles": os.path.join(self.bdir, "doubles-refused.tsv")}  # fmt: skip

    def sets(self) -> dict[str, str]:
        return {"wave_folder": self.artist, **self.opts.sets}

    # ---- steps

    def step_decode(self):
        twins = remove_alac_twins(self.src, os.path.join(self.out, "alac-twins.tsv"), tree=False,
                                  apply=not self.opts.plan)  # fmt: skip
        self.say(f"alac: {len(twins)} ALAC files beside a FLAC {'would go' if self.opts.plan else 'deleted'}"
                 " (alac-twins.tsv)")  # fmt: skip
        gone = {p for p, _ in twins} if self.opts.plan else set()
        total, nbytes, rows, stops = dec.decode(self.src, os.path.join(self.out, "decode.tsv"), self.s.workers, gone)
        ignored = len(rows) - len(stops)
        self.say(f"decode: {total} audio files ({nbytes / 1e9:.2f} GB), {len(stops)} failed, {ignored} ignored"
                 " (decode.tsv)")  # fmt: skip
        for p, s, c, _, e in [r for r in rows if r[3] == "stop"][:20]:
            self.say(f"  {os.path.relpath(p, self.share)} [{c}, {s} B]: {e[:150]}")
        if stops and not self.opts.accept_decode:
            raise Stop(f"decode: {len(stops)} of {total} files failed (decode.tsv); look, then rerun from normalise"
                       " with accept_decode")  # fmt: skip
        notes = [f"{len(stops)} failed decode, accepted"] if stops else []
        notes += [f"{ignored} decode errors ignored"] if ignored else []
        return "; ".join(notes)

    def step_normalise(self):
        out = os.path.join(self.out, "normalise")
        if not self.opts.plan:
            links.drop_leftovers(self.src)
        ours = self.ours()
        ops = norm_plan([self.src], out, self.share, ours)
        work = [o for o in ops if o["op"] != "skip"]
        images = [os.path.join(o["dir"], o["src"]) for o in work if o["op"] == "split"]
        need = sum(os.path.getsize(p) for p in images if os.path.exists(p))
        # an image or a file to convert is only read, then its link moves out
        copies = self.to_copy(ours, {os.path.join(o["dir"], o["src"]) for o in work if o["op"] != "retag"})
        need += sum(copies.values())
        if self.opts.plan:
            c = Counter(o["op"] for o in ops)
            self.say(f"normalise: would do {len(work)} ops ({len(images)} images, {need / 1e9:.2f} GB), "
                     + ", ".join(f"{k} {v}" for k, v in sorted(c.items())) + " (normalise/plan.json)")  # fmt: skip
            if copies:
                self.say(f"links: {len(copies)} audio files shared with the downloads would get their own copy,"
                         f" {sum(copies.values()) / 1e9:.2f} GB")  # fmt: skip
            self.space(need)
            return f"{len(images)} images to split" if images else ""
        self.space(need)  # the tracks are written before the image moves out
        self.copy_links(copies)
        failed, bad = [], []
        if work:
            scratch = os.path.join(str(self.s.scratch_dir), f"yamlo-{os.getpid()}")
            ctx = norm_apply.Ctx(out, self.share, scratch)
            norm_apply.apply(ops, ctx, workers=self.s.workers)
            verified = norm_apply.verify(ctx, follow=[self.moves, os.path.join(self.out, "parked.tsv")])
            bad = [r for r, problems in verified if problems]
            last = {}
            with open(os.path.join(out, "done.tsv"), encoding="utf-8") as fh:
                for r in csv.reader(fh, delimiter="\t"):
                    if len(r) > 8:
                        last["\t".join(r[1:4])] = r
            failed = [r for r in last.values() if r[4] == "failed"]
        skips = [o for o in ops if o["op"] == "skip"]
        self.say(f"normalise: {len(work)} ops ({len(images)} images), {len(failed)} failed, {len(bad)} not verified,"
                 f" {len(skips)} skipped (plan.md)")  # fmt: skip
        if failed or bad:
            raise Stop(f"normalise: {len(failed)} failed, {len(bad)} not verified (done.tsv, verify.tsv); look, then"
                       " rerun from manifest to go on without them")  # fmt: skip
        return f"{len(images)} images split" if images else ""

    def step_twins(self):
        units, _ = self.preflight()
        n = 0
        for u in units:
            n += len(remove_alac_twins(u, os.path.join(self.out, "alac-twins.tsv"), apply=not self.opts.plan))
        verb = "would go" if self.opts.plan else "deleted"
        self.say(f"twins: {n} ALAC files {verb}, FLAC beside them (alac-twins.tsv)")
        return f"{n} ALAC beside FLAC {verb}" if n else ""

    def step_manifest(self):
        if not self.opts.plan:  # an image that was not split goes in as it is
            rest = self.to_copy(self.ours())
            self.space(sum(rest.values()))
            self.copy_links(rest)
        files = sorted(set(lf.walk([self.src])) | set(lf.normalise_outputs(os.path.join(self.out, "normalise",
                                                                                        "done.tsv"))))  # fmt: skip
        if self.opts.plan:
            self.say(f"manifest: would hash {len(files)} audio files")
            return
        n = lf.manifest(files, self.manifest_path, self.s.workers)
        self.say(f"manifest: {n} rows (beets/manifest.tsv)")

    def step_import(self):
        units, linked = self.preflight()
        self.say(f"import: {len(units)} albums" + (f", {len(linked)} with hard links left out (linked.tsv)"
                                                   if linked else ""))  # fmt: skip
        if linked:
            with open(os.path.join(self.bdir, "linked.tsv"), "w", encoding="utf-8", newline="") as fh:
                w = csv.writer(fh, delimiter="\t")
                w.writerow(["folder", "hard-linked audio files", "example"])
                w.writerows([u, n, ex] for u, (n, ex) in sorted(linked.items()))
        self.before = {d: audio_count(d) for u in units for d in self.leaf_folders(u)}
        with open(os.path.join(self.bdir, "before.tsv"), "w", encoding="utf-8", newline="") as fh:
            csv.writer(fh, delimiter="\t").writerows(sorted(self.before.items()))
        if self.opts.plan:
            with open(os.path.join(self.bdir, "would-import.tsv"), "w", encoding="utf-8", newline="") as fh:
                csv.writer(fh, delimiter="\t").writerows([u] for u in units)
            return
        log = os.path.join(self.bdir, f"import-{time.strftime('%Y%m%d-%H%M')}.log")
        for i in range(0, len(units), BATCH):
            r = self.beets.import_folders(units[i : i + BATCH], overlay="move", logs=self.logs(), sets=self.sets(),
                                          as_is=self.opts.as_is, log_file=log)  # fmt: skip
            self._out(r)
            if r.returncode != 0:
                raise Stop(f"import: beet exited {r.returncode}")

    def _out(self, r) -> None:
        for line in (r.stdout + r.stderr).splitlines():
            self.log.write(line + "\n")
        self.log.flush()

    @staticmethod
    def leaf_folders(unit: str) -> list[str]:
        return [dp for dp, dns, fns in os.walk(unit) if any(ext_of(f) in AUDIO_EXTS and not junk_name(f) for f in fns)]

    def imported_sources(self) -> set[str]:
        return {os.path.dirname(s) for s in lf.read_moves(self.moves)}

    def step_identify(self):
        if self.opts.plan:
            self.say("identify: would look up the folders the tagger does not take")
            return
        if not self.opts.identify:
            self.say("identify: off")
            return
        from .identify.stages import empty_audio, run_stage1, run_stage2

        units, _ = self.preflight()
        imported = self.imported_sources()
        todo = [u for u in units if u not in imported and not any(s.startswith(u + os.sep) for s in imported)]
        self.say(f"identify: {len(todo)} folders")
        if not todo:
            return
        mb = self.lookups
        if mb is None:
            from .identify.lookups import Lookups
            from .net import Client

            mb = Lookups(Client(self.s.user_agent))
        stage1 = run_stage1(todo, mb, self.bdir)
        rows = run_stage2([stage1[u] for u in todo if u in stage1], mb, self.bdir)
        log = os.path.join(self.bdir, f"import-identified-{time.strftime('%Y%m%d-%H%M')}.log")
        n = 0
        for folder in todo:
            r = rows.get(folder)
            if not r or len(r) < 4 or not r[2] or not 1 <= int(r[1]) <= self.opts.max_candidates:
                continue
            if not os.path.isdir(folder) or not self.leaf_folders(folder):
                continue
            z, total = empty_audio(folder)
            if z:
                self.say(f"- {z} of {total} audio files empty, left out: {os.path.relpath(folder, self.share)}")
                continue
            how = r[3]
            # an exact Disc ID or barcode, or a catalogue number with the same
            # track count, makes a weaker distance strong enough
            overlay = "identified" if how in ("exact", "catno") else "move"
            res = self.beets.import_folders([folder], overlay=overlay, logs=self.logs(),
                                            sets={**self.sets(), "identified": how}, search_ids=r[2].split(),
                                            log_file=log)  # fmt: skip
            self._out(res)
            n += 1
        self.say(f"identify: {n} folders tried with their candidates")

    def step_check(self):
        if not os.path.exists(self.moves):
            self.say("check: nothing was moved" if not self.opts.plan else "check: would check every moved file")
            return
        rows = lf.check(self.manifest_path, self.moves, os.path.join(self.bdir, "check.tsv"), self.s.workers)
        bad = [r for r in rows if r[2]]
        problems = self.counts()
        self.say(f"check: {len(rows)} moved files, {len(bad)} with problems; rule 14: {len(problems)} problems")
        if bad or problems:
            raise Stop(f"check: {len(bad)} moved files with problems (beets/check.tsv), {len(problems)} count"
                       " problems (beets/counts.tsv)")  # fmt: skip

    def counts(self) -> list[str]:
        """Rule 14 for each album the tagger took: every source folder's files
        moved out and none left, the album folder grown by as many; and, for
        an album matched to a release, track numbers that do not repeat and
        discs without a gap (holes are allowed: a rip may lack tracks). An
        album taken as it is keeps the rip's own numbering, which says
        nothing about a release."""
        before = getattr(self, "before", None)
        if before is None:
            path = os.path.join(self.bdir, "before.tsv")
            before = {}
            if os.path.exists(path):
                with open(path, encoding="utf-8") as fh:
                    before = {r[0]: int(r[1]) for r in csv.reader(fh, delimiter="\t") if len(r) > 1}
        moves = lf.read_moves(self.moves)
        by_album: dict[str, list[tuple[str, str]]] = {}
        for s, d in moves.items():
            by_album.setdefault(os.path.dirname(d), []).append((s, d))
        moved = Counter(os.path.dirname(s) for s in moves)
        problems = []
        for album, pairs in sorted(by_album.items()):
            srcs = {os.path.dirname(s) for s, _ in pairs}
            dests = {d for _, d in pairs}
            present = audio_count(album)
            others = present - sum(os.path.exists(d) for d in dests)
            c = Counts(before={f: before.get(f, moved[f]) for f in srcs}, moved={f: moved[f] for f in srcs},
                       left={f: audio_count(f) for f in srcs}, album_before=others, album_after=present)  # fmt: skip
            # a folder in two albums: each album grew by part of it, and says so
            problems += [f"{album}: {p}" for p in count_check(c)]
            numbers = self.track_numbers(album)
            problems += [f"{album}: {p}" for p in scramble_check(numbers) if "repeat" in p or "missing" in p]
        with open(os.path.join(self.bdir, "counts.tsv"), "w", encoding="utf-8", newline="") as fh:
            csv.writer(fh, delimiter="\t").writerows([p] for p in problems)
        return problems

    def track_numbers(self, album: str) -> list[tuple[int, int]]:
        """(disc, track) of the album's items matched to a release."""
        r = self.beets.run(["ls", "-f", "$disc $track $mb_albumid", f"path:{album}"])
        out = []
        for line in r.stdout.splitlines():
            parts = line.split()
            if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
                out.append((int(parts[0]), int(parts[1])))
        return out

    def step_extras(self):
        if not os.path.exists(self.moves):
            return
        c = lf.extras(self.moves, [self.src], os.path.join(self.bdir, "extras.tsv"), apply=not self.opts.plan)
        self.say("extras: " + (", ".join(f"{k} {v}" for k, v in sorted(c.items())) or "nothing"))

    def step_torrents(self):
        if self.opts.plan or not self.s.torrents_dir:
            n = sum(f.lower().endswith(".torrent") for _, _, fs in os.walk(self.src) for f in fs)
            self.say(f"torrents: {n} .torrent files" + (", would copy into the store" if self.opts.plan else
                                                        ", no store set"))  # fmt: skip
            return
        c = lf.torrents([self.src], str(self.s.torrents_dir))
        self.say("torrents: " + (", ".join(f"{k} {v}" for k, v in sorted(c.items())) or "none"))

    def step_park(self):
        units, _ = self.preflight()
        if not units:
            self.say("park: nothing left to park")
            return 0
        if not self.s.inbox_dir and not self.opts.plan:
            raise Stop("park: no inbox set")
        inbox = str(self.s.inbox_dir or os.path.join(self.out, "inbox"))
        try:
            c = lf.park(units, self.src, self.share, inbox, os.path.join(self.out, "parked.tsv"),
                        apply=not self.opts.plan)  # fmt: skip
        except FileExistsError as e:
            raise Stop(str(e)) from None
        verb = "would park, if the tagger took none of them," if self.opts.plan else "parked"
        self.say(f"park: {c['album']} albums {verb}, {c['torrent']} torrents beside them -> {inbox}")
        return c["album"]

    def step_tidy(self):
        store = str(self.s.torrents_dir or os.path.join(self.out, "torrents"))
        c = lf.tidy([self.src], store, self.bdir, apply=not self.opts.plan)
        self.say("tidy: " + ", ".join(f"{k} {v}" for k, v in sorted(c.items())))

    # ---- the whole

    def go(self) -> str:
        """Every step from opts.start: "ok" or "stopped:<step>" (status.json
        has the details). In a plan, every step runs and the stops are
        listed."""
        start = self.opts.start
        try:
            self.begin(start)
            for step in STEPS[STEPS.index(start) :]:
                self.run_step(step)
        except Stop as e:
            return self.stopped(e.step, e)
        return self.finish()

    def begin(self, start: str, resume: bool = False) -> None:
        """Before the first step of a run: the folder is there, its layout
        is one the import can take, and the volume has room. resume: the
        notes and stops of the steps already run are kept."""
        if start not in STEPS:
            raise SystemExit(f"no step {start}: one of {', '.join(STEPS)}")
        self.say(f"{'plan' if self.opts.plan else 'run'}: {self.artist}, from {start}")
        if not os.path.isdir(self.src):
            raise SystemExit(f"no folder {self.src}")
        if resume:
            st = self.read_status()
            self.notes, self.stops = list(st.get("notes", [])), list(st.get("stops", []))
            self.status(status=f"running:{start}")
        else:
            self.status(status=f"running:{start}", started=now(), note="", notes=[], stops=[])
        try:
            self.preflight()
            self.space()
        except Stop as e:
            self._stop(start, e)

    def run_step(self, step: str) -> str:
        """One step; its note (or ""). A stop raises `Stop` with .step set,
        except in a plan, where it is listed and the plan goes on."""
        self.status(status=f"running:{step}")
        t0 = time.time()
        try:
            res = getattr(self, f"step_{step}")()
            note = res if isinstance(res, str) else ""
            if note:
                self.notes.append(note)
            self.say(f"== {step} done in {time.time() - t0:.0f}s")
            self.space()
        except Stop as e:
            self._stop(step, e)
            return ""
        finally:
            self.status(notes=self.notes, stops=self.stops)
        return note

    def _stop(self, step: str, e: Stop) -> None:
        if not self.opts.plan:
            e.step = step
            raise e
        self.say(f"WOULD STOP at {step}: {e}")
        self.stops.append(f"{step}: {e}")

    def finish(self) -> str:
        """After the last step: "ok", "planned" or "would stop:<step>"."""
        left = sum(audio_count(d) for d, _, _ in os.walk(self.src)) if os.path.isdir(self.src) else 0
        if left and not self.opts.plan:
            self.notes.append(f"{left} audio files still in the folder")
        if self.stops:
            status = "would stop:" + self.stops[0].split(":")[0]
        else:
            status = "planned" if self.opts.plan else "ok"
        self.status(status=status, note="; ".join(self.notes), notes=self.notes, stops=self.stops)
        self.say(f"{self.artist}: {status}" + (f"; {'; '.join(self.notes)}" if self.notes else ""))
        self.log.close()
        return status

    def read_status(self) -> dict:
        path = os.path.join(self.out, "status.json")
        if not os.path.exists(path):
            return {}
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)

    def parked(self) -> int:
        """Albums this artist has in the inbox (parked.tsv)."""
        path = os.path.join(self.out, "parked.tsv")
        if not os.path.exists(path):
            return 0
        with open(path, encoding="utf-8") as fh:
            return sum(1 for r in csv.reader(fh, delimiter="\t") if len(r) > 1 and r[1] == "album")

    def stopped(self, step: str, e: Stop) -> str:
        self.say(f"STOPPED at {step}: {e}")
        self.status(status=f"stopped:{step}", note=str(e)[:300])
        self.log.close()
        return f"stopped:{step}"


def make_beets(settings, music_root: str, plugins: list[str] | None = None):
    """beets as the settings describe it: yamlo's own config dir, with beets'
    database named apart (beets_config_dir + beets_library); or one directory
    holding both (beets_dir). A setting missing is a `Stop`."""
    from .beets import Beets

    own = settings.beets_config_dir
    need = ("beets_config_dir", "beets_library", "library_dir") if own else ("beets_dir", "library_dir")
    missing = [n for n in need if not getattr(settings, n)]
    if missing:
        raise Stop(f"settings missing for the import: {', '.join(missing)}")
    return Beets(
        str(own or settings.beets_dir),
        str(settings.library_dir),
        music_root=music_root,
        torrents_dir=str(settings.torrents_dir or ""),
        plugins=plugins,
        library_db=str(settings.beets_library) if own else "",
        statefile=str(getattr(settings, "beets_statefile", None) or ""),
    )


def work_dir(settings) -> str:
    """Where the library work keeps its state: the work dir, or <music root>/_yamlo."""
    return str(settings.work_dir) if settings.work_dir else os.path.join(str(settings.music_root), "_yamlo")


class Locked(Exception):  # noqa: N818
    """Another run holds the lock; the message names it."""


def lock(work_dir: str, artist: str, steal: bool = False, holder: str = "") -> str:
    """One artist at a time: a lock file naming who holds it (artist, holder,
    time). A holder that finds its own name in the lock takes it over: a
    task resumed after a restart."""
    os.makedirs(work_dir, exist_ok=True)
    path = os.path.join(work_dir, "lock")
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        held = lock_holder(work_dir)
        if not steal and not (holder and held.split("\t")[1:2] == [holder]):
            raise Locked(f"locked by: {held}; if that run is gone, steal the lock") from None
        fd = os.open(path, os.O_WRONLY | os.O_TRUNC)
    os.write(fd, f"{artist}\t{holder or os.environ.get('HOSTNAME', '?')}\t{now()}\n".encode())
    os.close(fd)
    return path


def lock_holder(work_dir: str) -> str:
    """What the lock file says ("" when there is none)."""
    try:
        with open(os.path.join(work_dir, "lock"), encoding="utf-8") as fh:
            return fh.read().strip()
    except FileNotFoundError:
        return ""


def run_artist(settings, folder: str, opts: Options, out: str | None = None, say=print, lookups=None) -> str:
    p = Pipeline(settings, folder, opts, out, say, lookups)
    if opts.plan:
        return p.go()
    try:
        lk = lock(os.path.dirname(p.out), p.artist, opts.steal_lock)
    except Locked as e:
        raise SystemExit(str(e)) from None
    try:
        return p.go()
    finally:
        os.unlink(lk)
