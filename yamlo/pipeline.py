"""One artist folder through every step, in order:

  decode     every audio file is decoded in full (decode.tsv). A spare copy
             beside a sound FLAC of the same track is marked to be skipped or
             removed (spares.py), so a damaged one never stops the run. Any
             other file that fails stops it unless the decode rules let it
             pass; accept_decode goes on with it listed.
  spectrum   every lossless file's spectrum: one that ends where an MP3
             encoder cuts was probably made from an MP3. Its release waits
             for a person (held.tsv, with the spectrogram).
  normalise  plan, apply, verify: TTA to FLAC, mis-decoded tags re-decoded;
             a failed op stops. A release of one file per disc (wholes/) is
             left as it is, here and in the import.
  twins      the spare copies again, ALACs across each album.
  manifest   the audio hash of every file, before anything moves.
  import     the tagger over the album folders, ten per run (its extras
             are swept when it exits); hard-linked folders are left out
             (linked.tsv).
  identify   rip logs, cues, track lengths, then the scans, for the
             folders the tagger did not take; the import of what that found.
  discs      the releases of one file per disc: matched by yamlo itself, and
             into the library uncut, a hard link staying one, with a cue
             sheet each. What is not sure waits for a person (held.tsv).
  check      every moved file against the manifest, as many files out as in
             (rule 14), and the cue sheets written; any problem stops.
  extras     artwork, logs and cues the tagger left behind.
  torrents   every .torrent into the store.
  park       what was not taken moves to the inbox, same path.
  tidy       empty folders go; redundant .torrent files are listed.

`plan=True` writes nothing under the music root: the steps that only read
(decode, the normalise plan, the album folders) run in full and the rest say
what they would do, into the output folder. A step that would stop the run
is recorded, and the plan goes on.

The run does not start, and stops between steps, when the volume has less
free space than the floor, or would have after what the run copies
(rule 6). One artist runs at a time (a lock file in the work dir). Nothing
is deleted except ALAC twins and empty folders.
"""

import concurrent.futures as cf
import csv
import hashlib
import json
import os
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime

from . import decode as dec
from . import gains, links
from . import library_files as lf
from .media import Counts, count_check, scramble_check
from .normalise import apply as norm_apply
from .normalise.plan import plan as norm_plan
from .text import AUDIO_EXTS, ext_of, junk_name
from .wholes import parts

STEPS = ["decode", "spectrum", "normalise", "twins", "manifest", "import", "identify", "discs", "check", "extras",
         "torrents", "park", "tidy"]  # fmt: skip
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
        self.held_path = os.path.join(self.bdir, "held.tsv")
        self.conn = None  # yamlo's database; the task gives its own
        self._wholes: dict | None = None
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

    def sort(self) -> tuple[list[str], dict, dict, dict]:
        """The album folders by the way each takes: (for the tagger, {folder:
        hard links} it leaves out, {folder: the whole-disc release in it},
        {folder: why it waits for a person})."""
        units, linked = self.preflight()
        if self._wholes is None:
            self._wholes = {u: r for u in sorted({*units, *linked}) if (r := parts.read(u)) is not None}
        there = {*units, *linked}
        wholes = {u: r for u, r in self._wholes.items() if u in there}
        held = {u: r for u, r in read_held(self.held_path).items() if u in there}
        own = {*wholes, *held}
        return [u for u in units if u not in own], {u: v for u, v in linked.items() if u not in own}, wholes, held

    def hold(self, unit: str, kind: str, why: str, more: dict | None = None) -> None:
        """The folder waits for a person: it is parked, and its card says why."""
        said = json.dumps(more or {}, ensure_ascii=False)
        with open(self.held_path, "a", encoding="utf-8", newline="") as fh:
            csv.writer(fh, delimiter="\t").writerow([now(), unit, kind, why, said])

    def left_alone(self) -> set[str]:
        """The audio of the folders the tagger never sees: links stay links."""
        _, _, wholes, held = self.sort()
        return set(lf.walk(sorted({*wholes, *held})))

    @property
    def db(self):
        if self.conn is None:
            from . import db

            self.conn = db.open_db(self.s.app_db)
        return self.conn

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
        if os.path.exists(self.held_path):
            os.remove(self.held_path)  # of an earlier run
        tsv = os.path.join(self.out, "decode.tsv")
        total, nbytes, rows, stops = dec.decode(self.src, tsv, self.s.workers)
        spare = self.sweep()
        spare.alac()
        spare.lossy({r[0] for r in rows})
        gone = {*spare.marked, *spare.removed}
        self._wholes = None
        self.say(f"spare copies: {spare.said() or 'none'} (alac-twins.tsv)")
        rows, stops = [r for r in rows if r[0] not in gone], [p for p in stops if p not in gone]
        dec.write_rows(tsv, rows)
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
        notes += [spare.said()] if gone else []
        return "; ".join(notes)

    def sweep(self, top: str = ""):
        from .spares import Sweep

        return Sweep(self.db, self.s, self.artist, top or self.src, self.out, apply=not self.opts.plan)

    def step_spectrum(self):
        """Lossless files that end where an MP3 encoder cuts (fakes.py)."""
        from . import fakes
        from .spectrum import render

        units, linked, wholes, _ = self.sort()
        by_unit = {u: sorted(lf.walk([u])) for u in sorted({*units, *linked, *wholes})}
        paths = [p for ps in by_unit.values() for p in ps]
        with cf.ThreadPoolExecutor(self.s.workers) as ex:
            seen = dict(zip(paths, ex.map(fakes.look, paths), strict=True))
        n = 0
        for u, ps in by_unit.items():
            cut = [(p, seen[p]) for p in ps if seen[p] and seen[p]["cut"]]
            if not cut:
                continue
            n += 1
            files = []
            for p, x in cut:
                name = os.path.relpath(p, u)
                pic = os.path.join(self.out, "spectra", hashlib.sha1(p.encode()).hexdigest()[:16] + ".png")
                try:
                    data = render(p, name, x["hz"])
                    os.makedirs(os.path.dirname(pic), exist_ok=True)
                    with open(pic, "wb") as fh:
                        fh.write(data)
                except Exception as e:  # noqa: BLE001 -- the finding stands without its picture
                    self.say(f"spectrum: no picture of {name}: {type(e).__name__}")
                    pic = ""
                files.append({"name": name, "hz": x["hz"], "fall": x["fall"], "picture": pic})
            looked = sum(seen[p] is not None for p in ps)
            why = (f"{len(cut)} of {looked} lossless files end at {min(x['hz'] for _, x in cut) / 1000:.1f} kHz or a"
                   " little above, as an MP3 does")  # fmt: skip
            self.hold(u, "spectrum", why, {"files": files})
            self.say(f"spectrum: waits: {os.path.relpath(u, self.share)}: {why}")
        checked = sum(x is not None for x in seen.values())
        self.say(f"spectrum: {checked} of {len(paths)} files looked at, {n} releases wait for a person")
        return f"{n} releases may be made from MP3s" if n else ""

    def step_normalise(self):
        out = os.path.join(self.out, "normalise")
        if not self.opts.plan:
            links.drop_leftovers(self.src)
        ours = self.ours()
        _, _, wholes, held = self.sort()
        if wholes:
            self.say(f"normalise: {len(wholes)} releases of one file per disc are left as they are")
        ops = norm_plan([self.src], out, self.share, ours, leave={*wholes, *held})
        work = [o for o in ops if o["op"] != "skip"]
        images = [os.path.join(o["dir"], o["src"]) for o in work if o["op"] == "split"]
        need = sum(os.path.getsize(p) for p in images if os.path.exists(p))
        # an image or a file to convert is only read, then its link moves out
        read_only = {os.path.join(o["dir"], o["src"]) for o in work if o["op"] != "retag"}
        copies = self.to_copy(ours, read_only | self.left_alone())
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
        spare = self.sweep()
        for u in units:
            spare.alac(u, tree=True)
        self.say(f"twins: {spare.said() or 'nothing'} (alac-twins.tsv)")
        return spare.said()

    def step_manifest(self):
        if not self.opts.plan:  # an image that was not split goes in as it is
            rest = self.to_copy(self.ours(), self.left_alone())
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
        units, linked, wholes, _ = self.sort()
        self.say(f"import: {len(units)} albums" + (f", {len(linked)} with hard links left out (linked.tsv)"
                                                   if linked else ""))  # fmt: skip
        if linked:
            with open(os.path.join(self.bdir, "linked.tsv"), "w", encoding="utf-8", newline="") as fh:
                w = csv.writer(fh, delimiter="\t")
                w.writerow(["folder", "hard-linked audio files", "example"])
                w.writerows([u, n, ex] for u, (n, ex) in sorted(linked.items()))
        self.before = {d: audio_count(d) for u in [*units, *wholes] for d in self.leaf_folders(u)}
        with open(os.path.join(self.bdir, "before.tsv"), "w", encoding="utf-8", newline="") as fh:
            csv.writer(fh, delimiter="\t").writerows(sorted(self.before.items()))
        if self.opts.plan:
            with open(os.path.join(self.bdir, "would-import.tsv"), "w", encoding="utf-8", newline="") as fh:
                csv.writer(fh, delimiter="\t").writerows([u] for u in units)
            return
        log = os.path.join(self.bdir, f"import-{time.strftime('%Y%m%d-%H%M')}.log")
        before = lf.read_moves(self.moves)
        for i in range(0, len(units), BATCH):
            r = self.beets.import_folders(units[i : i + BATCH], overlay="move", logs=self.logs(), sets=self.sets(),
                                          as_is=self.opts.as_is, log_file=log)  # fmt: skip
            self._out(r)
            if r.returncode != 0:
                raise Stop(f"import: beet exited {r.returncode}")
        if self.opts.as_is:
            now = lf.read_moves(self.moves)
            n, refused = gains.save(self.beets, [d for s, d in now.items() if before.get(s) != d])
            self.say(f"levelling: written into {n} files" + (f", not into {len(refused)}: {refused[:3]}"
                                                             if refused else ""))  # fmt: skip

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

        units, _, _, _ = self.sort()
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

    def step_discs(self):
        from .wholes import file as filing

        _, _, wholes, held = self.sort()
        todo = {u: r for u, r in wholes.items() if u not in held}
        if self.opts.plan:
            sure = sum(not r.why for r in todo.values())
            self.say(f"discs: {len(todo)} releases of one file per disc: {sure} would be matched,"
                     f" {len(todo) - sure} wait for a person")  # fmt: skip
            return f"{len(todo)} releases stay one file per disc" if todo else ""
        place = self.place
        took = []
        todo = {u: r for u, r in todo.items() if os.path.isdir(u) and self.leaf_folders(u)}
        waits: Counter = Counter()
        for u, r in todo.items():
            rel = os.path.relpath(u, self.share)
            if r.why:
                self.hold(u, "cannot-play", r.why[0], {"all": r.why})
                waits["cannot play whole"] += 1
                self.say(f"discs: waits: {rel}: {r.why[0]}")
                continue
            m = self.match(r)
            have = self.has_release(m.release) if m.release else ""
            why = have or m.why
            if not why:
                try:
                    took.append(filing.put(self.db, self.s, place, r, m.places, m.release, "import", self.client()))
                    self.say(f"discs: in: {rel}: {m.release['id']}")
                    continue
                except filing.Refused as e:
                    why = str(e)
            self.hold(u, "no-match", why, {"evidence": m.evidence, "candidates": (m.fits or m.found)[:20]})
            waits["not sure"] += 1
            self.say(f"discs: waits: {rel}: {why} ({'; '.join(m.evidence)})")
        self.say(f"discs: {len(took)} releases in the library, uncut"
                 + "".join(f", {n} {k}" for k, n in sorted(waits.items())))  # fmt: skip
        n = sum(waits.values())
        return f"{n} whole-disc releases wait for a person" if n else ""

    @property
    def place(self):
        from .picks import Place

        return Place(self.artist, self.out)

    def client(self):
        """For covers and releases; None in a test that gives its own lookups."""
        if self.lookups is not None:
            return None
        from .identify.task import client_for

        return client_for(self.s, busy_attempts=20)

    def match(self, r):
        from .identify.lookups import Lookups
        from .identify.scans import Ocr
        from .picks import mb_release
        from .wholes.match import match

        if self.lookups is not None:
            return match(r, self.lookups, lambda i: self.lookups.full(i))
        if getattr(self, "_net", None) is None:
            client = self.client()
            self._net = (Lookups(client), client, Ocr(os.path.join(self.bdir, "ocr")))
        mb, client, ocr = self._net
        return match(r, mb, lambda i: mb_release(client, i), ocr)

    def has_release(self, release: dict) -> str:
        """Why the release is no news to the library; "" when it is."""
        from .wholes import store

        rid = release["id"]
        mine = store.by_release(self.db, rid)
        if mine:
            return f"the library has this release: {mine[0]['folder']}"
        r = self.beets.run(["ls", "-a", "-f", "$id\t$path", f"mb_albumid:{rid}"])
        line = next((x for x in r.stdout.splitlines() if "\t" in x), "")
        return f"the library has this release: {line.split(chr(9), 1)[1]}" if line else ""

    def step_check(self):
        if not os.path.exists(self.moves):
            self.say("check: nothing was moved" if not self.opts.plan else "check: would check every moved file")
            return
        from .picks import gathers, original, read_tsv, ungather

        chain, parked = gathers(self.place), read_tsv(os.path.join(self.out, "parked.tsv"))
        rows = lf.check(self.manifest_path, self.moves, os.path.join(self.bdir, "check.tsv"), self.s.workers,
                        self.moved(), lambda p: original(ungather(p, chain), parked))  # fmt: skip
        bad = [r for r in rows if r[2]]
        problems = self.counts() + self.disc_problems()
        self.say(f"check: {len(rows)} moved files, {len(bad)} with problems; rule 14: {len(problems)} problems")
        if bad or problems:
            raise Stop(f"check: {len(bad)} moved files with problems (beets/check.tsv), {len(problems)} count"
                       " problems (beets/counts.tsv)")  # fmt: skip

    def moved(self) -> dict[str, str]:
        """The moves that still stand: without the files a whole-disc album
        gave back or a person deleted, and one line for a file that came again."""
        from .wholes import store

        gone = store.gone_files(self.db)
        last = {d: s for s, d in lf.read_moves(self.moves).items()
                if s != d and (d not in gone or os.path.exists(d))}  # fmt: skip
        return {s: d for d, s in last.items()}

    def disc_problems(self) -> list[str]:
        """What is wrong with the cue sheets of this artist's whole discs."""
        from .wholes import file as filing
        from .wholes import store

        mine = [a for a in store.all_there(self.db) if a["artist_folder"] == self.artist]
        return [f"{a['folder']}: {p}" for a in mine for p in filing.verify(a, audio=False)]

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
        moves = self.moved()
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
        units, _, wholes, held = self.sort()
        units = sorted({*units, *wholes, *held})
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
            if not self.opts.plan:
                self.finish_begun()
            self.preflight()
            self.space()
        except Stop as e:
            self._stop(start, e)

    def finish_begun(self) -> None:
        """What a killed task had begun with a whole-disc album comes first:
        its other files are in this folder still."""
        from .wholes import file as filing

        if not os.path.isdir(os.path.join(self.out, "wholes")):
            return
        for x in filing.finish(self.db, self.s, self.place, self.client()):
            self.say(f"discs: a task cut short: {x['source']}: {x.get('why') or 'finished'}")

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


def read_held(path: str) -> dict[str, dict]:
    """{folder: {"kind", "why", ...}}: the folders a run left to a person."""
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as fh:
        return {r[1]: {"kind": r[2], "why": r[3], **json.loads(r[4])} for r in csv.reader(fh, delimiter="\t")
                if len(r) > 4}  # fmt: skip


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
        app_db=str(getattr(settings, "app_db", None) or ""),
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
