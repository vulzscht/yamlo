"""What a release folder holds, and how it lies on a release's media.

A part is one disc image with the tracks its cue gives, or the loose tracks
of one folder. A folder is a whole-disc release when it has an image at all,
unless the image's tracks lie beside it already split: then those are the
release, and the ordinary import takes them.

`Part.why` says why a music server would not play the part from one file (a
TTA image, a WavPack inside a disc image, a cue that does not fit): such a
release waits for a person, and is never cut on its own.
"""

import os
import re
from dataclasses import dataclass, field

import mutagen

from ..audio import wv_image
from ..media import map_groups, track_length
from ..normalise.cue import choose_cue
from ..normalise.plan import file_facts, find_images, run
from ..text import AUDIO_EXTS, SKIP_DIRS, ext_of, junk_name, read_tags

# the image formats a music server reading cue sheets plays as tracks
PLAYS = {"flac", "ape", "wv", "wav", "mp3"}
FRAMES = 75  # of a cue sheet, per second
TOLERANCE = 5.0  # seconds, or 1 % of the track (media.disc_fits)
NOT_AUDIO = "[data track]"
# media a rip of the audio leaves out
OTHER_MEDIA = re.compile(r"dvd|blu-?ray|vhs|video|umd|laserdisc|cd-rom", re.I)


@dataclass
class Part:
    folder: str
    files: list[str]  # the image's name, or the loose tracks' in order
    image: bool
    seconds: list[float]
    starts: list[int] = field(default_factory=list)  # each track's, in cue frames (an image)
    titles: list[str] = field(default_factory=list)  # as the cue has them
    performers: list[str] = field(default_factory=list)
    album: str = ""
    performer: str = ""
    rate: int = 44100
    duration: float = 0.0
    why: str = ""

    @property
    def paths(self) -> list[str]:
        return [os.path.join(self.folder, f) for f in self.files]

    @property
    def name(self) -> str:
        """The folder and the file, for the disc number in either."""
        return f"{os.path.basename(self.folder)} {os.path.splitext(self.files[0])[0]}" if self.image else (
            os.path.basename(self.folder))  # fmt: skip


@dataclass
class Release:
    unit: str
    parts: list[Part]

    @property
    def why(self) -> list[str]:
        return [f"{os.path.relpath(p.paths[0], self.unit)}: {p.why}" for p in self.parts if p.why]

    @property
    def images(self) -> list[Part]:
        return [p for p in self.parts if p.image]

    @property
    def tracks(self) -> int:
        return sum(len(p.seconds) for p in self.parts)


def natural(text: str) -> list:
    return [(0, int(x), "") if x.isdigit() else (1, 0, x.casefold()) for x in re.split(r"(\d+)", text) if x]


def audio_names(names) -> set[str]:
    return {n for n in names if ext_of(n) in AUDIO_EXTS and not n.startswith(".") and not junk_name(n)}


def starts_of(path: str, entry: dict, duration: float | None) -> list[int]:
    """Where each track of the cue starts, in cue frames; [] when the cue
    does not fit the image."""
    rate = 0
    if any("idx_samples" in t for t in entry["tracks"]):
        rate = mutagen.File(path).info.sample_rate
    at = [(t.get("idx") or {k: v * FRAMES // rate for k, v in t["idx_samples"].items()})[1] for t in entry["tracks"]]
    if any(b <= a for a, b in zip(at, at[1:], strict=False)) or (duration and at[-1] >= duration * FRAMES):
        return []
    return at


# what a tag can be written to (mediafile)
TAGGED = {"flac", "mp3", "m4a", "aac", "ogg", "oga", "opus", "wv", "ape", "wav", "aif", "aiff", "wma", "mpc", "dsf"}


def _video(path: str) -> bool:
    """A film in a container that may hold music alone; a cover is none."""
    if ext_of(path) != "mp4":
        return False
    rc, out, _ = run(["ffprobe", "-v", "error", "-select_streams", "V", "-show_entries", "stream=codec_type",
                      "-of", "csv=p=0", path])  # fmt: skip
    return rc == 0 and bool(out.strip())


def _in_order(dp: str, names: list[str]) -> list[str]:
    """Loose tracks by their own disc and track numbers when every one has
    its own, else by their names."""
    names, at = sorted(names, key=natural), {}
    for n in names:
        try:
            tags = read_tags(mutagen.File(os.path.join(dp, n)))[1]
            disc, track = (re.match(r"\d+", tags.get(k) or "") for k in ("disc", "track"))
        except Exception:  # noqa: BLE001 -- no tags to go by
            return names
        if not track:
            return names
        at[n] = (int(disc[0]) if disc else 1, int(track[0]))
    return sorted(names, key=at.get) if len(set(at.values())) == len(names) else names


def _image(dp: str, name: str, cues: list[dict], duration: float, error: str) -> Part:
    choice = choose_cue(cues)
    path, entry, said = os.path.join(dp, name), choice["entry"], choice["parsed"]["album"]
    part = Part(dp, [name], True, [], duration=duration or 0.0,
                titles=[t.get("title") or "" for t in entry["tracks"]],
                performers=[t.get("performer") or "" for t in entry["tracks"]],
                album=said.get("title") or "", performer=said.get("performer") or "")  # fmt: skip
    inside = wv_image(path)
    try:
        part.rate = inside.rate if inside else mutagen.File(path).info.sample_rate
    except Exception:  # noqa: BLE001 -- said below: it cannot be read
        part.rate = 0
    try:
        part.starts = starts_of(path, entry, duration)
    except (KeyError, ValueError, AttributeError):  # a cue without its index points
        part.starts = []
    ends = part.starts[1:] + [round((duration or 0) * FRAMES)]
    part.seconds = [(b - a) / FRAMES for a, b in zip(part.starts, ends, strict=True)] if part.starts else (
        [0.0] * len(entry["tracks"]))  # fmt: skip
    if error:
        part.why = f"it cannot be read ({error})"
    elif inside:
        part.why = "a WavPack inside a disc image does not play from one file"
    elif ext_of(name) not in PLAYS:
        part.why = f"a disc in one {ext_of(name).upper()} file does not play as tracks"
    elif not part.starts:
        part.why = "its cue does not fit it"
    elif not part.rate or part.rate % FRAMES:
        part.why = f"its sample rate ({part.rate} Hz) does not divide into cue frames"
    return part


def images_in(folder: str) -> list[Part]:
    """The disc images right in one folder, whatever lies beside them."""
    names = sorted(e.name for e in os.scandir(folder) if e.is_file(follow_symlinks=False))
    audio = audio_names(names)
    facts = {n: file_facts(os.path.join(folder, n)) for n in audio}
    found = find_images(folder, names, audio, facts)
    return [_image(folder, n, found[n], facts[n].duration, facts[n].error) for n in sorted(found, key=natural)]


def read(unit: str) -> Release | None:
    """The release as a whole-disc one, or None: no disc image, or only
    images whose tracks are there already split."""
    parts: list[Part] = []
    twice: set[str] = set()  # the images with their own tracks beside them
    for dp, dns, fns in os.walk(unit):
        dns[:] = sorted((d for d in dns if d not in SKIP_DIRS and not d.startswith((".", "@"))), key=natural)
        # a video beside the discs is no track of theirs
        audio = {n for n in audio_names(fns) if not _video(os.path.join(dp, n))}
        if not audio:
            continue
        facts = {n: file_facts(os.path.join(dp, n)) for n in audio}
        images = find_images(dp, sorted(fns), audio, facts)
        loose = _in_order(dp, [n for n in audio if n not in images])
        sound = [n for n in loose if not facts[n].error]
        twice |= {os.path.join(dp, n) for n, cues in images.items()
                  if len(sound) >= len(choose_cue(cues)["entry"]["tracks"])}  # fmt: skip
        parts += [_image(dp, n, images[n], facts[n].duration, facts[n].error) for n in sorted(images, key=natural)]
        if loose:
            why = next((f"{n} cannot be read ({facts[n].error})" for n in loose if facts[n].error), "")
            odd = next((n for n in loose if ext_of(n) not in TAGGED), "")
            parts.append(Part(dp, loose, False, [facts[n].duration or 0.0 for n in loose],
                              why=why or (f"{odd}: a file of that kind takes no tags" if odd else "")))  # fmt: skip
    if all(p.paths[0] in twice for p in parts if p.image):
        return None
    for p in parts:
        if p.paths[0] in twice:
            p.why = p.why or "its tracks lie beside it already, but not those of the other discs"
    parts.sort(key=lambda p: natural(os.path.relpath(p.paths[0], unit)))
    return Release(unit, parts)


# --- onto a release -----------------------------------------------------------------------------


def media_of(rel: dict) -> list[dict]:
    """The release's media with their audio tracks only: a video or a data
    track is none, and a medium without any is left out."""
    out = []
    for m in sorted(rel.get("media") or [], key=lambda m: m.get("position") or 0):
        tracks = []
        for t in m.get("tracks") or []:
            rec = t.get("recording") or {}
            if not rec.get("video") and (t.get("title") or rec.get("title")) != NOT_AUDIO:
                tracks.append(t)
        if tracks:
            out.append({**m, "position": m.get("position") or 1, "tracks": tracks})
    return out


def _near(got: float, want: float) -> bool:
    return not want or abs(got - want) <= max(TOLERANCE, want / 100)


def _run(parts: list[Part], media: list[dict], lengths: bool) -> list[tuple[int, int]] | None:
    """The parts in order along the release: a record's sides, several to a
    medium. A part never spans two media."""
    out, left = [], [m for m in media]
    at = 0
    for p in parts:
        while left and at >= len(left[0]["tracks"]):
            left.pop(0)
            at = 0
        if not left:
            return None
        here = left[0]["tracks"][at : at + len(p.seconds)]
        if len(here) < len(p.seconds):
            return None
        if lengths and not all(_near(s, track_length(t)) for s, t in zip(p.seconds, here, strict=True)):
            return None
        out.append((left[0]["position"], at))
        at += len(p.seconds)
    return out if left and at == len(left[0]["tracks"]) else None


def lay(parts: list[Part], rel: dict, lengths: bool = True, whole: bool = True) -> list[tuple[int, int]] | str:
    """For each part (medium position, the first of its tracks there), or why
    the release does not fit. lengths=False: by the track counts alone.
    whole: every audio medium of the release must be there (a DVD may lack)."""
    media = media_of(rel)
    if not media:
        return "the release has no track list"
    keys = {(i, n): s for i, p in enumerate(parts) for n, s in enumerate(p.seconds)}
    bare = media if lengths else [{**m, "tracks": [{} for _ in m["tracks"]]} for m in media]
    groups = [(str(i), p.name, [[(i, n) for n in range(len(p.seconds))]]) for i, p in enumerate(parts)]
    got = map_groups(groups, bare, lambda k: keys[k])
    if isinstance(got, str):
        along = _run(parts, media, lengths)
        if along is None:
            return got
        out = along
    else:
        out = [(got[str(i)][0], 0) for i in range(len(parts))]
    if whole:
        used = {pos for pos, _ in out}
        lack = [m for m in media if m["position"] not in used and not OTHER_MEDIA.search(m.get("format") or "")]
        if lack:
            return f"the release has {len(lack)} more disc{'s' if len(lack) > 1 else ''}"
    return out
