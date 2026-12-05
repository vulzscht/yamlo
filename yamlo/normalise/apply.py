"""Apply a normalise plan, and verify what it did.

Every source that is replaced moves to <out>/originals/<its path under the
share root>; nothing is deleted here except by `verify(...,
delete_verified=True)`, which a person runs."""

import concurrent.futures as cf
import csv
import hashlib
import json
import os
import re
import threading
import time
import traceback
from collections import Counter, defaultdict
from datetime import UTC, datetime

import mutagen
from mutagen.apev2 import APEv2
from mutagen.flac import FLAC

from ..text import AUDIO_EXTS, ext_of, fix_mojibake, safe_name
from ..write import guarded, set_tags
from .pcm import (
    check_flac,
    check_length,
    check_track,
    decode_raw,
    encode,
    encode_track,
    md5_range,
    mp3_frames,
    pcm_md5,
    run,
    segments,
    split_codec,
)
from .tags import save_cover, source_tags

# temporary outputs start with a dot: a tagger ignores dotfiles, so a killed
# run leaves nothing it would import
TMP = ".yamlo-tmp-"


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class Ctx:
    """Where originals go and what paths are relative to."""

    def __init__(self, out_dir: str, share_root: str, work_root: str):
        self.out = out_dir
        self.share = share_root
        self.work = work_root


def quarantine(path: str, ctx: Ctx) -> str:
    dst = os.path.join(ctx.out, "originals", os.path.relpath(path, ctx.share))
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if os.path.exists(dst):
        raise RuntimeError(f"already in originals: {dst}")
    os.rename(path, dst)
    return dst


def audio_below(dp: str) -> list[str]:
    """Audio files in the folders under dp, not dp itself."""
    out = []
    for sub, dns, fns in os.walk(dp):
        dns[:] = sorted(d for d in dns if not d.startswith((".", "@")))
        if sub != dp:
            out += [os.path.join(sub, f) for f in sorted(fns) if ext_of(f) in AUDIO_EXTS]
    return out


def _clean_tmp(*dirs: str) -> None:
    for d in dirs:
        for n in os.listdir(d):
            if n.startswith(TMP):
                os.unlink(os.path.join(d, n))


def _track_tags(op, img_tags, album, t, i, n_tracks, title, dp):
    tags = {k: v for k, v in img_tags.items() if k not in ("TITLE", "TRACKNUMBER", "TRACKTOTAL", "ISRC")}
    alb_artist = album.get("performer") or (img_tags.get("ALBUMARTIST") or img_tags.get("ARTIST") or [""])[0]
    tags.update({
        "TITLE": [title],
        "ARTIST": [fix_mojibake(t.get("performer") or "") or alb_artist],
        "ALBUMARTIST": [alb_artist],
        "ALBUM": [album.get("title") or (img_tags.get("ALBUM") or [os.path.basename(dp)])[0]],
        "TRACKNUMBER": [str(i)],
        "TRACKTOTAL": [str(n_tracks)],
    })  # fmt: skip
    for ck, vk in (("date", "DATE"), ("genre", "GENRE")):
        if album.get(ck) and vk not in img_tags:
            tags[vk] = [album[ck]]
    if op["discs"] > 1:
        tags["DISCNUMBER"], tags["DISCTOTAL"] = [str(op["disc"])], [str(op["discs"])]
    return tags


def split_mp3(op: dict, ctx: Ctx) -> dict:
    """An MP3 image split at its cue points by copying whole frames, never
    re-encoded: a cue point falls on the nearest frame (26 ms at 44.1 kHz).
    The tracks' frames, read back after tagging, must be the image's, byte
    for byte; each track must decode with at most 5 bad frames (a cut can
    leave a frame's bit reservoir pointing into the track before)."""
    dp, src = op["dir"], os.path.join(op["dir"], op["src"])
    with open(src, "rb") as fh:
        data = fh.read()
    frames, rate, spf = mp3_frames(data)
    check_length(op, len(frames) * spf, rate)
    segs = segments(op, rate, len(frames) * spf)
    cuts = [round(a / spf) for _, a, _ in segs] + [len(frames)]
    if any(b <= a for a, b in zip(cuts, cuts[1:], strict=False)):
        raise RuntimeError("cue points closer than one MP3 frame")
    names_here = os.listdir(dp)
    img_tags, cover = source_tags(src)
    album = {k: fix_mojibake(v) for k, v in op["parsed"]["album"].items() if isinstance(v, str)}
    disc_pre = f"{op['disc']}-" if op["discs"] > 1 else ""
    outs = []
    try:
        whole = hashlib.md5()
        for i, ((t, _, _), f0, f1) in enumerate(zip(segs, cuts, cuts[1:], strict=False), 1):
            title = fix_mojibake(t.get("title") or f"Track {i:02d}")
            name = safe_name(f"{disc_pre}{i:02d} - {title}") + ".mp3"
            final = os.path.join(dp, name)
            if os.path.exists(final) or name in names_here:
                raise RuntimeError(f"{name} exists")
            tmp = os.path.join(dp, f"{TMP}{i:02d}.mp3")
            audio = b"".join(data[o : o + n] for o, n in frames[f0:f1])
            with open(tmp, "wb") as fh:
                fh.write(audio)
            set_tags(tmp, _track_tags(op, img_tags, album, t, i, len(segs), title, dp), "mp3")
            with open(tmp, "rb") as fh:
                got = fh.read()
            got_audio = b"".join(got[o : o + n] for o, n in mp3_frames(got)[0])
            if got_audio != audio:
                raise RuntimeError(f"{name}: its frames after tagging are not the image's")
            whole.update(got_audio)
            rc, _, err = run(["ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-i", tmp,
                              "-map", "0:a:0", "-f", "null", "-"])  # fmt: skip
            bad = [ln for ln in err.splitlines() if ln.strip()]
            if rc != 0 or len(bad) > 5:
                raise RuntimeError(f"{name}: decode: {' '.join(bad)[:200] or rc}")
            outs.append((tmp, final))
        if whole.hexdigest() != hashlib.md5(b"".join(data[o : o + n] for o, n in frames)).hexdigest():
            raise RuntimeError("the tracks' frames are not the image's")
        cov = save_cover(dp, cover, names_here, TMP)
        if cov:
            outs.append(cov)
        for tmp, final in outs:
            os.rename(tmp, final)
        return {
            "outputs": [f for _, f in outs],
            "moved": [quarantine(src, ctx)],
            "detail": f"{len(segs)} mp3 tracks, {rate} Hz, {len(frames)} frames copied, not re-encoded",
        }
    except BaseException:
        _clean_tmp(dp)
        raise


def do_split(op: dict, ctx: Ctx, work: str) -> dict:
    dp, src = op["dir"], os.path.join(op["dir"], op["src"])
    if ext_of(src) == "mp3":
        if op["op"] != "split":
            raise RuntimeError("an MP3 image beside its tracks: not compared")
        return split_mp3(op, ctx)
    raw = os.path.join(work, "image.raw")
    dp_out = dp  # where the tracks are written
    rate, ch, bits, frames, src_md5 = decode_raw(src, raw)
    try:
        if ext_of(src) == "flac":
            m = FLAC(src).info.md5_signature
            if m and f"{m:032x}" != src_md5:
                raise RuntimeError("the image's own decode does not match its STREAMINFO MD5")
        check_length(op, frames, rate)
        fb = ch * bits // 8
        segs = segments(op, rate, frames)
        names_here = os.listdir(dp)

        also = []  # files that go to originals with the image
        twins = {}  # track number -> the ALAC file with the same audio
        if op["op"] == "redundant":
            want = Counter(md5_range(raw, a * fb, b * fb) for _, a, b in segs)
            have, by_md5 = Counter(), {}
            for f in [os.path.join(dp, n) for n in op["others"]]:
                h = pcm_md5(f, work)
                have[h] += 1
                by_md5.setdefault(h, f)
            if want - have:
                # the tracks may sit in a folder under the image (CD1/)
                for f in audio_below(dp):
                    h = pcm_md5(f, work)
                    have[h] += 1
                    by_md5.setdefault(h, f)
            missing = want - have
            _, a1, b1 = segs[0]
            t1 = md5_range(raw, a1 * fb, b1 * fb)
            short1 = md5_range(raw, op["pregap"] * fb, b1 * fb) if op["pregap"] else None
            # track 1 beside it may lack the pregap (ripped from INDEX 01)
            pregap_only = bool(missing) and list(missing.elements()) == [t1] and short1 in by_md5
            if missing and not pregap_only:
                raise RuntimeError(f"{sum(missing.values())} of {len(segs)} tracks are not among the files beside it")
            matched = sorted({by_md5[h] for h in want if h in by_md5} | ({by_md5[short1]} if pregap_only else set()))
            if not all(ext_of(f) in ("m4a", "alac", "mp4") for f in matched):
                if pregap_only:
                    raise RuntimeError(f"1 of {len(segs)} tracks is not among the files beside it (track 1)")
                return {"outputs": [], "moved": [quarantine(src, ctx)],
                        "detail": f"{len(segs)} tracks already here, identical"}  # fmt: skip
            # its tracks are ALAC: the image is split to FLAC in the folder the
            # ALACs are in, and they go to originals (FLAC over ALAC); each FLAC
            # takes its tags from its ALAC twin, since a placeholder cue
            # ("Unknown Artist", "Track01") is common while the ALACs carry the
            # real ones
            also = matched
            for i, (_, a, b) in enumerate(segs, 1):
                h = md5_range(raw, a * fb, b * fb)
                twins[i] = by_md5.get(h) or (by_md5.get(short1) if i == 1 and pregap_only else None)
            dirs = {os.path.dirname(f) for f in matched}
            if len(dirs) == 1:
                dp_out = dirs.pop()
                names_here = os.listdir(dp_out)

        img_tags, cover = source_tags(src)
        album = {k: fix_mojibake(v) for k, v in op["parsed"]["album"].items() if isinstance(v, str)}
        disc_pre = f"{op['disc']}-" if op["discs"] > 1 else ""
        codec = split_codec(op["src"])
        outs = []
        for i, (t, a, b) in enumerate(segs, 1):
            twin_tags, twin_cover = source_tags(twins.get(i))
            if cover is None and twin_cover:
                cover = twin_cover
            title = fix_mojibake((twin_tags.get("TITLE") or [None])[0] or t.get("title") or f"Track {i:02d}")
            name = safe_name(f"{disc_pre}{i:02d} - {title}") + f".{codec}"
            final = os.path.join(dp_out, name)
            if os.path.exists(final) or name in names_here:
                raise RuntimeError(f"{name} exists")
            tmp = os.path.join(dp_out, f"{TMP}{i:02d}.{codec}")
            encode_track(codec, raw, rate, ch, bits, a, b, tmp, work)
            tags = _track_tags(op, img_tags, album, t, i, len(segs), title, dp)
            if t.get("isrc"):
                tags["ISRC"] = [t["isrc"]]
            if t.get("songwriter"):
                tags["COMPOSER"] = [fix_mojibake(t["songwriter"])]
            if album.get("catalog") and re.fullmatch(r"\d{12,13}", album["catalog"]):
                tags["BARCODE"] = [album["catalog"]]
            if twin_tags:  # the ALAC twin's tags win over the cue's and the image's
                tags.update({k: v for k, v in twin_tags.items()
                             if k not in ("TRACKNUMBER", "TRACKTOTAL", "DISCNUMBER", "DISCTOTAL")})  # fmt: skip
            set_tags(tmp, tags, codec)
            check_track(codec, tmp, md5_range(raw, a * fb, b * fb), b - a, work)
            outs.append((tmp, final))
        if sum(b - a for _, a, b in segs) != frames:
            raise RuntimeError("tracks do not add up to the image")
        cov = save_cover(dp_out, cover, names_here, TMP)
        if cov:
            outs.append(cov)
        for tmp, final in outs:
            os.rename(tmp, final)
        moved = [quarantine(src, ctx)] + [quarantine(p, ctx) for p in also]
        detail = f"{len(segs)} {codec} tracks, {rate} Hz/{bits} bit, image MD5 {src_md5}"
        if also:
            detail += f"; split over its {len(also)} ALAC tracks, to originals"
        return {"outputs": [f for _, f in outs], "moved": moved, "detail": detail}
    except BaseException:
        _clean_tmp(*{dp, dp_out})
        raise
    finally:
        if os.path.exists(raw):
            os.unlink(raw)


def do_convert(op: dict, ctx: Ctx, work: str) -> dict:
    dp, src = op["dir"], os.path.join(op["dir"], op["src"])
    raw = os.path.join(work, "src.raw")
    tmp = os.path.join(dp, f"{TMP}{os.path.splitext(op['src'])[0][:80]}.flac")
    final = os.path.join(dp, os.path.splitext(op["src"])[0] + ".flac")
    try:
        rate, ch, bits, frames, md5 = decode_raw(src, raw)
        check_length(op, frames, rate)
        encode(raw, rate, ch, bits, 0, None, tmp)
        tags, cover = source_tags(src)
        set_tags(tmp, tags, "flac")
        check_flac(tmp, md5, frames)
        if os.path.exists(final):
            raise RuntimeError(f"{os.path.basename(final)} exists")
        outs = [(tmp, final)]
        cov = save_cover(dp, cover, os.listdir(dp), TMP)
        if cov:
            outs.append(cov)
        for t, f in outs:
            os.rename(t, f)
        return {"outputs": [f for _, f in outs], "moved": [quarantine(src, ctx)],
                "detail": f"{rate} Hz/{bits} bit, PCM MD5 {md5}"}  # fmt: skip
    except BaseException:
        _clean_tmp(dp)
        raise
    finally:
        if os.path.exists(raw):
            os.unlink(raw)


def do_retag(op: dict, ctx: Ctx, work: str) -> dict:
    """Re-decode mis-decoded text tags in place, through the guarded write."""
    path = os.path.join(op["dir"], op["src"])
    changes: list = []

    def change(p: str) -> None:
        f = mutagen.File(p)
        t = f.tags
        if t is not None and hasattr(t, "getall"):  # ID3
            ver = t.version[1] if t.version[0] == 2 and t.version[1] in (3, 4) else 4
            for fr in list(t.values()):
                if not hasattr(fr, "text") or not fr.FrameID.startswith("T"):
                    continue
                vals = [str(x) for x in fr.text]
                new = [fix_mojibake(x) for x in vals]
                if new != vals:
                    changes.append((fr.FrameID, vals, new))
                    fr.text = new
                    fr.encoding = 3 if ver == 4 else 1  # UTF-8 needs v2.4; v2.3 gets UTF-16
            if changes:
                t.save(p, v2_version=ver)
        elif t is not None:
            for k in list(t.keys()):
                v = t[k]
                if isinstance(t, APEv2) and getattr(v, "kind", 0) != 0:
                    continue
                vals = [str(x) for x in (v if isinstance(v, list) else [v])]
                new = [fix_mojibake(x) for x in vals]
                if new != vals:
                    changes.append((k, vals, new))
                    t[k] = new
            if changes:
                f.save()

    guarded(path, change)
    return {"outputs": [path], "moved": [], "detail": json.dumps(changes, ensure_ascii=False)}


OPS = {"split": do_split, "redundant": do_split, "convert": do_convert, "retag": do_retag}


def work_one(op: dict, ctx: Ctx) -> tuple[dict, str, dict, float]:
    work = os.path.join(ctx.work, f"w{threading.get_ident()}")  # one scratch dir per worker thread
    os.makedirs(work, exist_ok=True)
    t0 = time.time()
    try:
        return op, "ok", OPS[op["op"]](op, ctx, work), time.time() - t0
    except Exception as e:  # noqa: BLE001 -- a failed folder is a finding, not a crash
        detail = " ".join(f"{type(e).__name__}: {e}".split())[:400]
        return op, "failed", {"outputs": [], "moved": [], "detail": detail,
                              "trace": traceback.format_exc()[-800:]}, time.time() - t0  # fmt: skip


def key(op: dict) -> str:
    return f"{op['op']}\t{op['dir']}\t{op.get('src', '')}"


def done_keys(out_dir: str) -> set[str]:
    """Ops whose last row in done.tsv is ok."""
    p = os.path.join(out_dir, "done.tsv")
    if not os.path.exists(p):
        return set()
    last = {}
    with open(p, encoding="utf-8") as fh:
        for r in csv.reader(fh, delimiter="\t"):
            if len(r) > 4:
                last["\t".join(r[1:4])] = r[4]
    return {k for k, v in last.items() if v == "ok"}


def apply(ops: list[dict], ctx: Ctx, workers: int = 3, only: set[str] | None = None, limit: int = 0) -> Counter:
    """Run every op not done yet, a folder's ops in order in one worker;
    each result is a row of done.tsv. Returns {(op, status): count}."""
    done = done_keys(ctx.out)
    ops = [o for o in ops if o["op"] != "skip" and key(o) not in done and (not only or o["op"] in only)]
    by_dir = defaultdict(list)
    for o in ops:
        by_dir[o["dir"]].append(o)
    dirs = sorted(by_dir)[: limit or None]
    counts: Counter = Counter()
    os.makedirs(ctx.out, exist_ok=True)
    with open(os.path.join(ctx.out, "done.tsv"), "a", encoding="utf-8", newline="") as log:
        w = csv.writer(log, delimiter="\t")

        def folder(d):
            return [work_one(o, ctx) for o in by_dir[d]]

        with cf.ThreadPoolExecutor(workers) as ex:
            for fut in cf.as_completed([ex.submit(folder, d) for d in dirs]):
                for op, status, res, secs in fut.result():
                    counts[(op["op"], status)] += 1
                    w.writerow([now(), op["op"], op["dir"], op.get("src", ""), status, f"{secs:.0f}",
                                json.dumps(res["outputs"], ensure_ascii=False),
                                json.dumps(res["moved"], ensure_ascii=False), res["detail"]])  # fmt: skip
                    log.flush()
    return counts


# --- verify ------------------------------------------------------------------


def follow_map(paths: list[str]) -> tuple[dict[str, str], list[tuple[str, str]]]:
    """Where outputs went later: a tagger's move log (file -> file) and the
    park log (an album folder -> the inbox). Both are
    <time> <event> <from> <to> ..."""
    files, dirs = {}, []
    for p in paths:
        if not os.path.exists(p):
            continue
        with open(p, encoding="utf-8") as fh:
            for r in csv.reader(fh, delimiter="\t"):
                if len(r) >= 4 and r[2].startswith("/"):
                    if r[1] == "album":
                        dirs.append((r[2], r[3]))
                    else:
                        files[r[2]] = r[3]
    return files, dirs


def where_now(path: str, files: dict[str, str], dirs: list[tuple[str, str]]) -> str:
    for _ in range(8):
        if path in files:
            path = files[path]
            continue
        for a, b in dirs:
            if path.startswith(a + os.sep):
                path = b + path[len(a) :]
                break
        else:
            return path
    return path


def verify(ctx: Ctx, follow: list[str] = (), delete_verified: bool = False) -> list[tuple[list[str], list[str]]]:
    """Every ok op of done.tsv checked again where its outputs are now:
    present, and FLAC/WavPack outputs decode. verify.tsv says each. With
    delete_verified (a person's call) the originals of verified ops go."""
    files, dirs = follow_map(list(follow))
    last = {}
    with open(os.path.join(ctx.out, "done.tsv"), encoding="utf-8") as fh:
        for r in csv.reader(fh, delimiter="\t"):
            if len(r) > 8:
                last["\t".join(r[1:4])] = r
    rows = [r for r in last.values() if r[4] == "ok"]
    out = []
    for r in rows:
        op, outputs, moved = r[1], json.loads(r[6]), json.loads(r[7])
        problems = []
        for o in outputs:
            o = where_now(o, files, dirs)
            # only audio decides: a cover or cue an op wrote may have moved on
            # as an album extra, which the tagger's move log does not follow
            if not os.path.exists(o) and ext_of(o) in AUDIO_EXTS:
                problems.append(f"missing {o}")
            elif o.endswith((".flac", ".wv")) and op != "retag":
                cmd = ["flac", "-t", "-s", o] if o.endswith(".flac") else ["wvunpack", "-q", "-v", o]
                rc, _, err = run(cmd)
                if rc != 0:
                    problems.append(f"{cmd[0]} {os.path.basename(o)}: {err.strip()[:120]}")
        gone = [m for m in moved if not os.path.exists(m)]
        if moved and len(gone) == len(moved) and not problems:
            # every original of this op is gone already (freed by an earlier
            # run): nothing is left to free, and that is not a problem
            out.append((r, []))
            continue
        for m in gone:
            back = os.path.join(ctx.share, os.path.relpath(m, os.path.join(ctx.out, "originals")))
            if not (m.lower().endswith(".cue") and os.path.exists(back)):
                problems.append(f"original gone: {m}")
        out.append((r, problems))
    with open(os.path.join(ctx.out, "verify.tsv"), "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, delimiter="\t")
        w.writerow(["op", "dir", "src", "ok", "problems", "originals"])
        for r, problems in out:
            w.writerow([r[1], r[2], r[3], int(not problems), "; ".join(problems), r[7]])
    if delete_verified:
        for r, problems in out:
            if not problems:
                for m in json.loads(r[7]):
                    if os.path.exists(m):
                        os.unlink(m)
    return out
