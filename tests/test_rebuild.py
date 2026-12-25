"""The library made again from its records: every format, copied, converted
and cut, comes out as it was from sources under other names; what is missing
is said; and the records outlive the library."""

import csv
import gzip
import hashlib
import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, ID3, TIT2
from mutagen.mp4 import MP4, MP4Cover
from mutagen.wave import WAVE
from mutagen.wavpack import WavPack
from test_pipeline import settings_for

from yamlo import db, fixtures, tasks
from yamlo.audio import audio_hash
from yamlo.normalise import pcm
from yamlo.rebuild import parts, save
from yamlo.worker import Worker, ensure_schedules

TOOLS = all(map(shutil.which, ("ffmpeg", "flac", "wavpack", "wvunpack")))
needs_tools = pytest.mark.skipif(not TOOLS, reason="needs ffmpeg, flac and wavpack (the image has them)")
FRONT = b"\xff\xd8\xff" + os.urandom(20000)


@pytest.fixture
def s(tmp_path):
    out = settings_for(tmp_path, rebuild_dir=tmp_path / "records", beets_library=tmp_path / "beets" / "library.db",
                       work_dir=tmp_path / "work")  # fmt: skip
    for d in (out.library_dir, out.beets_library.parent):
        d.mkdir(parents=True)
    return out


def tag(path: Path, title: str) -> None:
    """Tags and a cover, as a tagger writes them."""
    ext = path.suffix[1:]
    if ext == "flac":
        f = FLAC(path)
        p = Picture()
        p.data, p.type, p.mime = FRONT, 3, "image/jpeg"
        f.add_picture(p)
        f["title"] = title
        f.save()
    elif ext == "mp3":
        t = ID3()
        t.add(TIT2(encoding=3, text=title))
        t.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="", data=FRONT))
        t.save(path)
    elif ext == "m4a":
        f = MP4(path)
        f["\xa9nam"], f["covr"] = title, [MP4Cover(FRONT)]
        f.save()
    elif ext == "wv":
        f = WavPack(path)
        f["Title"] = title
        f.save()
    elif ext == "wav":
        f = WAVE(path)
        f.add_tags()
        f.tags.add(TIT2(encoding=3, text=title))
        f.save()


def beets(s) -> None:
    """beets' library as the folders are now: an album per folder with audio at its top."""
    from beets.library import Item, Library

    s.beets_library.unlink(missing_ok=True)
    lib = Library(str(s.beets_library), str(s.library_dir))
    for d in sorted(s.library_dir.glob("*/*")):
        items = [Item(path=os.fsencode(str(p)), title=p.stem) for p in sorted(d.rglob("*")) if save._is_audio(str(p))]
        if items:
            lib.add_album(items)


def saved(s) -> dict:
    c = db.open_db(s.app_db)
    tid = tasks.enqueue(c, save.KIND)
    state = Worker(s, "w").run_once()
    t = c.execute("SELECT note, error FROM tasks WHERE id = ?", (tid,)).fetchone()
    r = c.execute("SELECT result FROM task_steps WHERE task_id = ?", (tid,)).fetchone()
    c.close()
    return {"state": state, "note": t["note"] or t["error"] or "", **(json.loads(r[0]) if r else {})}


def tree(root: Path) -> dict[str, tuple[str, int]]:
    return {str(p.relative_to(root)): (hashlib.md5(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
            for p in sorted(root.rglob("*")) if p.is_file()}  # fmt: skip


def rebuild(s, src: Path, to: Path, *more: str) -> tuple[int, str, dict[str, str]]:
    """Run the script as it lies among the records, with nothing of yamlo to import."""
    p = subprocess.run([sys.executable, "-I", str(s.rebuild_dir / save.SCRIPT), "--from", str(src), "--to", str(to),
                        *more], capture_output=True, text=True, cwd="/", timeout=300,
                       env={**os.environ, "XDG_CACHE_HOME": str(s.rebuild_dir.parent / "cache")})  # fmt: skip
    assert "Traceback" not in p.stderr, p.stderr
    report = {}
    if (to / "rebuild-report.tsv").exists():
        with open(to / "rebuild-report.tsv", encoding="utf-8") as fh:
            report = {r["file"]: r["result"] for r in csv.DictReader(fh, delimiter="\t")}
        (to / "rebuild-report.tsv").unlink()
    return p.returncode, p.stdout, report


def album(s, name: str) -> Path:
    d = s.library_dir / "Band" / name
    d.mkdir(parents=True)
    (d / "cover.jpg").write_bytes(FRONT)
    return d


def log_split(s, op: str, image: Path, outputs: list[Path], detail: str, artist="Band") -> None:
    """What the normalise step and the manifest write: the outputs before they moved."""
    home = s.work_dir / artist
    for sub in ("beets", "normalise"):
        (home / sub).mkdir(parents=True, exist_ok=True)
    was = [f"/was/{image.stem}/{p.name}" for p in outputs]
    with open(home / "normalise" / "done.tsv", "a", encoding="utf-8", newline="") as fh:
        csv.writer(fh, delimiter="\t").writerow(["t", op, "/was/" + image.parent.name, image.name, "ok", "1",
                                                 json.dumps(was), "[]", detail])  # fmt: skip
    with open(home / "beets" / "manifest.tsv", "a", encoding="utf-8", newline="") as fh:
        for w, p in zip(was, outputs, strict=True):
            csv.writer(fh, delimiter="\t").writerow([w, p.stat().st_size, *audio_hash(str(p))])


def tone(path: Path, seconds: float, freq: int, codec: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fixtures.tone(path, seconds, freq, ["-c:a", codec])
    return path


@pytest.fixture
def full(s, tmp_path):
    """A library of every kind, and its sources under other names."""
    src = tmp_path / "sources"
    # copied: every format with its own tags
    d = album(s, "Copied")
    for n, (ext, codec) in enumerate((("flac", "flac"), ("mp3", "libmp3lame"), ("m4a", "alac"), ("wv", "wavpack"),
                                      ("wav", "pcm_s16le")), 1):  # fmt: skip
        got = tone(src / "x" / f"renamed {9 - n}.{ext}", 2, 300 + 50 * n, codec)
        shutil.copy(got, d / f"{n:02d} Song.{ext}")
        tag(d / f"{n:02d} Song.{ext}", f"Song {n}")
    shutil.copy(d / "01 Song.flac", d / "01 Song again.flac")
    old = tone(src / "x" / "old ripper.flac", 2, 640, "flac")
    ID3(d / "02 Song.mp3").save(old)  # an ID3 tag in front of a FLAC
    assert old.read_bytes()[:3] == b"ID3"
    shutil.copy(old, d / "06 Song.flac")
    (d / "rip").mkdir()
    (d / "rip" / "rip.log").write_text("a log")
    scan = src / "x" / "Scans" / "booklet.png"
    scan.parent.mkdir()
    scan.write_bytes(os.urandom(200_000))
    (d / "artwork").mkdir()
    shutil.copy(scan, d / "artwork" / "booklet.png")
    # converted: a WAV that became a FLAC
    d = album(s, "Converted")
    wav = tone(src / "y" / "a.wav", 2, 700, "pcm_s16le")
    raw = str(tmp_path / "raw")
    rate, ch, bits, frames, md5 = pcm.decode_raw(str(wav), raw)
    pcm.encode(raw, rate, ch, bits, 0, None, str(d / "01 Conv.flac"))
    log_split(s, "convert", wav, [d / "01 Conv.flac"], f"PCM MD5 {md5}")
    tag(d / "01 Conv.flac", "Conv")
    # cut from a disc image, and from an MP3 one
    d = album(s, "Cut")
    image = tone(src / "z" / "disc.flac", 9, 900, "flac")
    rate, ch, bits, frames, md5 = pcm.decode_raw(str(image), raw)
    at, outs = [0, 100_000, 250_001, frames], []
    for n, (a, b) in enumerate(zip(at, at[1:], strict=False), 1):
        outs.append(d / f"{n:02d} Cut.flac")
        pcm.encode(raw, rate, ch, bits, a, b, str(outs[-1]))
    log_split(s, "split", image, outs, f"3 flac tracks, image MD5 {md5}")
    d = album(s, "Cut MP3")
    image = tone(src / "z" / "disc.mp3", 9, 1100, "libmp3lame")
    data = image.read_bytes()
    fr, mp3s = pcm.mp3_frames(data)[0], []
    for n, (a, b) in enumerate(((0, 100), (100, 220), (220, len(fr))), 1):
        mp3s.append(d / f"{n:02d} Cut.mp3")
        mp3s[-1].write_bytes(b"".join(data[o : o + z] for o, z in fr[a:b]))
    log_split(s, "split", image, mp3s, "3 mp3 tracks, 44100 Hz, frames copied, not re-encoded")
    for p in outs + mp3s:
        tag(p, p.stem)
    beets(s)
    return s, src


@needs_tools
def test_the_library_comes_back_as_it_was(full, tmp_path):
    s, src = full
    got = saved(s)
    assert got["state"] == "done" and got["written"] == 4 and got["left"] == 0, got
    before, sources, to = tree(s.library_dir), tree(src), tmp_path / "again"
    code, out, _ = rebuild(s, src, to, "--dry-run")
    assert code == 0 and not to.exists() and "NOT" not in out, out
    code, out, report = rebuild(s, src, to)
    assert code == 0, out
    assert tree(to) == before and tree(src) == sources
    assert set(report.values()) == {"as it was", "converted again: as it was", "cut again: as it was"}
    # what took a decode is known the next time, unless it changed
    kept = (tmp_path / "cache" / "yamlo-rebuild.tsv").read_text().splitlines()
    assert len(kept) == len(set(kept)) >= 3 and not any(".flac" in x or ".mp3" in x for x in kept)
    # what is there stays, what is not is made
    (to / "Band" / "Cut" / "02 Cut.flac").unlink()
    (to / "Band" / "Cut MP3" / "03 Cut.mp3").unlink()
    code, out, report = rebuild(s, src, to)
    assert code == 0 and tree(to) == before
    assert sorted(v for v in report.values() if v != "there already") == ["cut again: as it was"] * 2


@needs_tools
def test_a_cover_is_kept_once(full):
    s, _ = full
    saved(s)
    blobs = [p for p in (s.rebuild_dir / "blobs").rglob("*") if p.is_file()]
    assert sum(p.read_bytes() == FRONT for p in blobs) == 1
    assert sum(p.stat().st_size for p in s.rebuild_dir.rglob("*.gz")) < 60_000
    assert sum(p.stat().st_size for p in blobs) < 2 * len(FRONT)


@needs_tools
def test_missing_sources_are_named_and_only(full, tmp_path):
    s, src = full
    saved(s)
    shutil.rmtree(src / "z")
    code, out, report = rebuild(s, src, tmp_path / "again")
    assert code == 1 and "/was/z" in out
    assert sorted(k for k, v in report.items() if v == "NOT FOUND") == sorted(
        f"Band/{d}/{n:02d} Cut.{e}" for d, e in (("Cut", "flac"), ("Cut MP3", "mp3")) for n in (1, 2, 3))  # fmt: skip
    code, _, report = rebuild(s, src, tmp_path / "part", "--only", "converted")
    assert code == 0 and set(report) == {"Band/Converted/01 Conv.flac", "Band/Converted/cover.jpg"}


@needs_tools
def test_another_encoder_and_another_rip(s, tmp_path):
    src = tmp_path / "sources"
    d = album(s, "A")
    for n in (1, 2, 3):
        tone(d / f"{n:02d} T.flac", 2 + n / 2, 200 * n, "flac")
        subprocess.run(["flac", "-s", "-0", "-f", str(d / f"{n:02d} T.flac"), "-o", str(tmp_path / f"{n}.flac")])
        tag(d / f"{n:02d} T.flac", f"T{n}")
    beets(s)
    saved(s)
    (src / "same").mkdir(parents=True)
    for n in (1, 2, 3):
        shutil.move(tmp_path / f"{n}.flac", src / "same" / f"{n}.flac")
    code, _, report = rebuild(s, src, tmp_path / "one")
    assert code == 0 and report["Band/A/01 T.flac"] == "same audio, encoded again"
    f = FLAC(tmp_path / "one" / "Band" / "A" / "01 T.flac")
    assert f["title"] == ["T1"] and f.pictures[0].data == FRONT
    subprocess.run(["flac", "-t", "-s", f.filename], check=True)
    shutil.rmtree(src / "same")
    for n in (1, 2, 3):
        tone(src / "other" / f"{n} t.flac", 2.3 + n / 2, 200 * n + 7, "flac")
    code, _, report = rebuild(s, src, tmp_path / "two")
    assert code == 0 and report["Band/A/02 T.flac"] == "ANOTHER RIP, check it"
    assert FLAC(tmp_path / "two" / "Band" / "A" / "02 T.flac")["title"] == ["T2"]


@needs_tools
def test_only_what_changed_is_read_again(full, monkeypatch):
    s, _ = full
    saved(s)
    read = []
    real = parts.key
    monkeypatch.setattr(parts, "key", lambda p: read.append(p) or real(p))
    assert saved(s)["written"] == 0 and read == []
    f = ID3(s.library_dir / "Band" / "Copied" / "02 Song.mp3")
    f.add(TIT2(encoding=3, text="A new title"))
    f.save()
    os.rename(s.library_dir / "Band" / "Cut", s.library_dir / "Band" / "Cut [2]")
    beets(s)
    got = saved(s)
    assert (got["written"], got["gone"]) == (2, 1) and read == []  # neither tags nor a move change the audio
    names = {json.loads(gzip.decompress(p.read_bytes()))["folder"] for p in (s.rebuild_dir / "albums").iterdir()}
    assert "Band/Cut [2]" in names and "Band/Cut" not in names and len(list((s.rebuild_dir / "gone").iterdir())) == 1


@needs_tools
def test_the_records_outlive_the_library(full, monkeypatch):
    s, _ = full
    saved(s)
    before = tree(s.rebuild_dir)
    shutil.rmtree(s.library_dir / "Band")
    got = saved(s)  # the disk is empty, beets still has it all
    assert got["state"] == "done" and got["missing"] == 4 and tree(s.rebuild_dir) == before
    beets(s)
    monkeypatch.setattr(save, "GONE_FEW", 1)
    got = saved(s)  # beets lost it all at once, too
    assert got["state"] == "stopped" and "the records stay" in got["note"] and tree(s.rebuild_dir) == before


def test_pack_and_unpack():
    kept = {}

    def keep(b):
        kept[hashlib.sha256(b).hexdigest()] = b
        return hashlib.sha256(b).hexdigest()

    for data in (b"", b"abc", b"a" + FRONT + b"bc" + FRONT, bytes(9000), b"x" + bytes(9000), FRONT[:-1]):
        assert parts.unpack(parts.pack(data, [FRONT, FRONT[:50]], keep), kept.__getitem__) == data
    assert parts.pack(FRONT, [FRONT], keep) == [{"blob": hashlib.sha256(FRONT).hexdigest()}]


def test_the_script_holds_what_it_imports(tmp_path):
    (tmp_path / "rebuild.pyz").write_bytes(save.script())
    names = zipfile.ZipFile(tmp_path / "rebuild.pyz").namelist()
    assert "mutagen/flac.py" in names and "yamlo/rebuild/save.py" not in names
    p = subprocess.run([sys.executable, "-I", "-S", str(tmp_path / "rebuild.pyz"), "--help"], capture_output=True,
                       text=True)  # fmt: skip
    assert p.returncode == 0 and "--records" in p.stdout, p.stderr
    assert save.script() == save.script()


def test_off_without_a_folder_and_after_a_change(s):
    from dataclasses import replace

    c = db.open_db(s.app_db)
    off = replace(s, rebuild_dir=None)
    ensure_schedules(c, off)
    assert c.execute("SELECT enabled FROM schedules WHERE name = 'rebuild'").fetchone()[0] == 0
    assert save.queue_after(c, off, "rematch") is None and save.queue_after(c, s, "compare") is None
    assert save.queue_after(c, s, "rematch") and save.queue_after(c, s, "cover-apply") is None  # one waits already
    c.close()
