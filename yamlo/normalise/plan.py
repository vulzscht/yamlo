"""What normalise would do in each folder: nothing is changed here."""

import csv
import json
import os
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime

import mutagen

from ..audio import wv_image
from ..links import inode
from ..text import AUDIO_EXTS, SKIP_DIRS, TO_FLAC, ext_of, junk_name, mojibake, read_tags, run
from .cue import choose_cue, decode_cue, embedded_cue_text, flac_cuesheet, parse_cue_text, resolve

# the formats a music server does not scan and ffmpeg decodes: converted to
# FLAC (TO_FLAC also lists .ofr and .dff, which are left as they are)
CONVERT = {"tta"}
LOSSLESS_PROBED = {"flac", "alac", "ape", "wavpack", "tta", "tak", "shorten", "pcm_s16le", "pcm_s24le", "pcm_s32le"}


@dataclass
class Facts:
    """What the plan needs to know of one audio file."""

    codec: str = ""
    lossless: bool = False
    duration: float | None = None
    error: str = ""
    mojibake: str = ""
    cuesheet: bool = False


def file_facts(path: str) -> Facts:
    """A file's codec, length, readability, mis-decoded tags and embedded cue,
    read with mutagen, or ffprobe where mutagen cannot."""
    try:
        if os.path.getsize(path) == 0:
            return Facts(error="empty file")
    except OSError as e:
        return Facts(error=type(e).__name__)
    f = None
    try:
        f = mutagen.File(path)
    except Exception:  # noqa: BLE001  (unreadable to mutagen: try ffprobe)
        f = None
    image = wv_image(path)  # mutagen sees its tags at most, never its audio
    if f is None and image:
        return Facts(codec="wavpack", lossless=True, duration=image.seconds)
    if f is not None:
        _, tags, _, cue = read_tags(f)
        kind = next(
            (m for m in (mojibake(tags.get(k, "")) for k in ("artist", "albumartist", "album", "title")) if m), ""
        )
        codec = "wavpack" if image else type(f).__name__.lower()
        length = image.seconds if image else getattr(f.info, "length", None)
        return Facts(codec=codec, lossless=ext_of(path) in TO_FLAC or codec not in ("mp3", "oggvorbis", "opus", "asf"),
                     duration=length, mojibake=kind, cuesheet=cue)  # fmt: skip
    rc, out, _ = run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
                      "stream=codec_name:format=duration", "-of", "json", path])  # fmt: skip
    if rc != 0:
        return Facts(error="unreadable")
    d = json.loads(out)
    codec = ((d.get("streams") or [{}])[0]).get("codec_name", "")
    try:
        dur = float((d.get("format") or {}).get("duration"))
    except (TypeError, ValueError):
        dur = None
    return Facts(codec=codec, lossless=codec in LOSSLESS_PROBED, duration=dur)


def linked(path: str, ours: set[tuple[int, int]] = frozenset()) -> bool:
    """A file with another name elsewhere (a torrent client's or a download
    manager's copy): never written, never moved out. `ours`: inodes of the
    downloads folder (links.py), whose names here may move, and which the run
    copies before anything writes."""
    try:
        st = os.stat(path)
        return st.st_nlink > 1 and inode(st) not in ours
    except OSError:
        return False


def titled(path: str) -> bool:
    """A file whose tags name it."""
    try:
        f = mutagen.File(path)
    except Exception:  # noqa: BLE001  (unreadable: left as it is)
        return True
    return f is None or bool(read_tags(f)[1].get("title"))


def find_images(dp: str, names_here: list[str], audio: set[str], facts: dict[str, Facts]) -> dict[str, list[dict]]:
    """The folder's disc images: {image name: [its cues]} (choose_cue picks
    one), from the cue files beside them, then the cues kept inside the audio."""
    cues = []
    for n in names_here:
        if ext_of(n) != "cue":
            continue
        try:
            with open(os.path.join(dp, n), "rb") as fh:
                text, enc = decode_cue(fh.read(1 << 20))
        except OSError:
            continue
        p = parse_cue_text(text)
        for f in p["files"]:
            f["resolved"], f["exact"] = resolve(f["file"], audio)
        if len(p["files"]) == 1 and not p["files"][0]["resolved"]:
            # FILE names nothing here, but the cue is named after an image
            # that is ("X (CD2).cue" for "X (disk2).flac")
            f = p["files"][0]
            f["resolved"], _ = resolve(os.path.splitext(n)[0] + ".wav", audio)
            f["exact"] = False
        cues.append({"name": n, "encoding": enc, "parsed": p})
    images = defaultdict(list)  # image name -> [(cue, file entry)]
    for c in cues:
        here = [f for f in c["parsed"]["files"] if f["resolved"]]
        # a rip with a file per record side: a side with one track is an image
        # of that track, which only the cue names. A file with a title of its
        # own is a track already.
        sides = any(len(f["tracks"]) >= 2 for f in here)
        for f in here:
            one = sides and len(f["tracks"]) == 1 and not titled(os.path.join(dp, f["resolved"]))
            if len(f["tracks"]) >= 2 or one:
                images[f["resolved"]].append({**c, "exact": f["exact"], "entry": f})
    for n in sorted(audio):
        if n in images or not facts[n].cuesheet:
            continue
        path = os.path.join(dp, n)
        text = embedded_cue_text(path)
        p = parse_cue_text(text) if text else None
        if p and p["files"]:
            entry = max(p["files"], key=lambda f: len(f["tracks"]))
            # the FILE inside names the original rip; the image is this file
            p["files"] = [entry]
            images[n].append({"name": f"{n} (embedded)", "encoding": "embedded cuesheet", "parsed": p,
                              "exact": True, "entry": entry})  # fmt: skip
        elif ext_of(n) == "flac":
            p = flac_cuesheet(path)
            if p:
                images[n].append({"name": f"{n} (CUESHEET block)", "encoding": "FLAC CUESHEET", "parsed": p,
                                  "exact": True, "entry": p["files"][0]})  # fmt: skip
    return images


def plan_dir(dp: str, ours: set[tuple[int, int]] = frozenset()) -> list[dict]:
    try:
        names_here = sorted(os.listdir(dp))
    except OSError as e:
        return [{"op": "skip", "dir": dp, "why": f"listdir: {type(e).__name__}"}]
    audio = {n for n in names_here if ext_of(n) in AUDIO_EXTS and not n.startswith(".") and not junk_name(n)}
    facts = {n: file_facts(os.path.join(dp, n)) for n in audio}
    ops: list[dict] = []
    used: set[str] = set()

    images = find_images(dp, names_here, audio, facts)
    img_names = sorted(images)
    for disc, img in enumerate(img_names, 1):
        c = choose_cue(images[img])
        f = facts.get(img) or Facts()
        if linked(os.path.join(dp, img), ours):
            ops.append({"op": "skip", "dir": dp, "src": img, "why": "hard link: left as it is"})
            used.add(img)
            continue
        if f.error:
            ops.append({"op": "skip", "dir": dp, "src": img, "why": f"unreadable: {f.error}"})
            continue
        others = sorted(a for a in audio - set(img_names) if not facts[a].error)
        op = {"op": "split", "dir": dp, "src": img, "cue": c["name"], "cue_encoding": c["encoding"],
              "cue_exact": c["exact"], "cues": sorted({x["name"] for x in images[img] if not x["name"].endswith(")")}),
              "tracks": len(c["entry"]["tracks"]), "disc": disc, "discs": len(img_names),
              "duration": f.duration, "parsed": c["parsed"], "entry": c["entry"]}  # fmt: skip
        if len(others) >= len(c["entry"]["tracks"]):
            # tracks already split beside it: compare, do not split twice
            op["op"] = "redundant"
            op["others"] = others
        ops.append(op)
        used.add(img)

    # formats a music server does not scan
    for n in sorted(audio - used):
        if ext_of(n) not in TO_FLAC:
            continue
        if ext_of(n) not in CONVERT:
            used.add(n)  # left as it is
            continue
        f = facts[n]
        if linked(os.path.join(dp, n), ours):
            ops.append({"op": "skip", "dir": dp, "src": n, "why": "hard link: left as it is"})
        elif f.error:
            ops.append({"op": "skip", "dir": dp, "src": n, "why": f"unreadable: {f.error}"})
        elif not f.lossless:
            ops.append({"op": "skip", "dir": dp, "src": n, "why": f"lossy inside: codec {f.codec}"})
        elif os.path.splitext(n)[0] + ".flac" in names_here:
            ops.append({"op": "skip", "dir": dp, "src": n, "why": "a .flac of that name exists"})
        else:
            ops.append({"op": "convert", "dir": dp, "src": n, "duration": f.duration})
        used.add(n)

    # tags in the wrong code page
    for n in sorted(audio - used):
        f = facts[n]
        if f.mojibake and linked(os.path.join(dp, n), ours):
            ops.append({"op": "skip", "dir": dp, "src": n, "why": "hard link: tags not written"})
        elif f.mojibake in ("cp1251", "utf8"):
            ops.append({"op": "retag", "dir": dp, "src": n})
        elif f.mojibake == "lost":
            ops.append({"op": "skip", "dir": dp, "src": n, "why": "tags already '????': not recoverable"})
    return ops


def folders_under(roots: list[str]) -> list[str]:
    """Every folder under the roots that holds audio or a cue sheet."""
    out = []
    for root in roots:
        for dp, dns, fns in os.walk(root):
            dns[:] = sorted(d for d in dns if d not in SKIP_DIRS and not d.startswith((".", "@")))
            if any(ext_of(f) in AUDIO_EXTS or ext_of(f) == "cue" for f in fns if not f.startswith(".")):
                out.append(dp)
    return out


def plan(roots: list[str], out_dir: str, share_root: str, ours: set[tuple[int, int]] = frozenset(),
         leave: set[str] = frozenset()) -> list[dict]:  # fmt: skip
    """Plan every folder under the roots, those under `leave` left out; writes plan.json, plan.tsv, plan.md
    in out_dir and returns the ops."""
    ops = []
    for dp in folders_under(roots):
        if any(dp == u or dp.startswith(u + os.sep) for u in leave):
            continue
        ops.extend(plan_dir(dp, ours))
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "plan.json"), "w", encoding="utf-8") as fh:
        json.dump(ops, fh, ensure_ascii=False, indent=0)
    with open(os.path.join(out_dir, "plan.tsv"), "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, delimiter="\t")
        w.writerow(["op", "dir", "src", "detail"])
        for o in ops:
            if o["op"] in ("split", "redundant"):
                stem = "" if o["cue_exact"] else ", FILE resolved by stem"
                detail = f"{o['tracks']} tracks from {o['cue']} ({o['cue_encoding']}{stem})"
            else:
                detail = o.get("why", "")
            w.writerow([o["op"], os.path.relpath(o["dir"], share_root), o.get("src", ""), detail])
    c = Counter(o["op"] for o in ops)
    when = datetime.now(UTC).isoformat(timespec="minutes")
    lines = [f"# normalise plan ({when})", "", f"Folders with work: {len({o['dir'] for o in ops})}.", "",
             "| op | count |", "| --- | ---: |"] + [f"| {k} | {v} |" for k, v in sorted(c.items())]  # fmt: skip
    lines += ["", "Skipped:", ""] + [
        f"- `{os.path.relpath(o['dir'], share_root)}/{o.get('src', '')}`: {o['why']}" for o in ops if o["op"] == "skip"
    ]
    with open(os.path.join(out_dir, "plan.md"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    return ops
