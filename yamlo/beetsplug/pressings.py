"""Tell pressings of one album apart, or refuse to guess.

Collections keep other pressings of an album in folders named for them:
"Album (Limited Edition. Some Records)", "Album (Universal Russia 2002)",
"Album (74321 75819 2)". The files rarely say which pressing they are (no
label, no catalogue number), and beets then picks among identical track
lists at random: two pressings can end up as one release.

hints   Before matching, the release details in the folder name (label,
        catalogue number, country, remaster year, media) become the
        album's `label`, `catalognum`, `country`, `year`, `media`, in
        memory only. beets' distance compares exactly those, and
        `musicbrainz.extra_tags` sends them with the search. A value already
        in the files wins over the folder.
guard   After matching: if the best candidate has a rival, another release
        of the same release group within `margin` of its distance, beets
        is guessing. If exactly one of the tied releases agrees with every
        hint from the folder name (catalogue numbers compared without a
        label prefix, labels by their words), that one is taken. Otherwise
        the recommendation drops below "strong", so `import -q` falls back
        (skip, or as-is where the config says so) and the folder waits for a
        person. Each such folder goes to $BEETS_AMBIGUOUS (a TSV) when that
        is set.
doubles After that: if the release beets is about to take is already an
        album in the library (the same mb_albumid), or was taken earlier in
        this import, the recommendation drops below "strong" too: a second
        copy of one release is a double, not a pressing (a backup copy of a
        whole artist folder brings every album in twice). The folder stays
        where it is, for review. Unless this copy is clearly better
        (lossless over lossy, more bits or a higher sample rate, a quarter
        more bitrate) and has every track: then it comes in, and the worse
        copy is the double that goes ("upgrade"). Each one goes to
        $BEETS_DOUBLES (a TSV) when that is set, with the album it doubles
        and "refused" or "upgrade".

Config (`pressings:`): `margin` (default 0.02), `doubles` (default yes;
an intake that must take every copy turns it off).
"""

import csv
import os
import re
from datetime import UTC, datetime

from beets.autotag import Recommendation
from beets.dbcore.query import MatchQuery
from beets.plugins import BeetsPlugin

DISC_DIR = re.compile(r"^\s*[\[(]?\s*(cd|disc|disk|диск)\s*[-_.]?\s*\d+", re.I)
COUNTRY = {
    "japan": "JP",
    "japanese": "JP",
    "jp": "JP",
    "jpn": "JP",
    "russia": "RU",
    "russian": "RU",
    "ukraine": "UA",
    "germany": "DE",
    "german": "DE",
    "usa": "US",
    "us": "US",
    "uk": "GB",
    "england": "GB",
    "europe": "XE",
    "eu": "XE",
    "korea": "KR",
    "korean": "KR",
    "taiwan": "TW",
    "brazil": "BR",
    "finland": "FI",
    "france": "FR",
    "italy": "IT",
    "poland": "PL",
    "canada": "CA",
    "australia": "AU",
    "netherlands": "NL",
    "sweden": "SE",
    "china": "CN",
    "hong kong": "HK",
}
MEDIA = {
    "vinyl": "Vinyl",
    "lp": "Vinyl",
    "sacd": "SACD",
    "shm-cd": "SHM-CD",
    "shmcd": "SHM-CD",
    "blu-spec cd": "Blu-spec CD",
    "hdcd": "HDCD",
    "cassette": "Cassette",
    "dvd-audio": "DVD-Audio",
    "web": "Digital Media",
}
LABEL_WORDS = re.compile(
    r"\b(records?|recordings|music|entertainment|label|productions|musik|disques|"
    r"spinefarm|nuclear blast|century media|universal|sony|emi|warner|columbia|"
    r"drakkar|victor|avex|king|pony canyon|lantis|toshiba|polydor|epic|virgin)\b",
    re.I,
)
NOT_LABEL = re.compile(
    r"\b(edition|remaster(ed)?|version|reissue|bonus|limited|deluxe|collector'?s?|"
    r"official|expanded|anniversary|digipak|jewel|special|press(ing)?|flac|mp3|lossless|"
    r"single|ep|live|promo|cd\d?|\dcd|metal|rock)\b",
    re.I,
)
CATNO = re.compile(r"^[A-Z0-9][A-Z0-9 .\-/]{2,24}$", re.I)
YEAR = re.compile(r"\b(19[5-9]\d|20[0-4]\d)\b")
QUALITY = re.compile(r"kbps|khz|\bbit\b|\bv[0-2]\b", re.I)
# a catalogue number inside a longer part: UICY-91069, 25DP 5234, MR 406-2
CAT_TOKEN = re.compile(r"\b([A-Z]{2,6}[- ]?\d{2,6}(?:-\d{1,3})?|\d{2}[A-Z]{2}[ -]?\d{3,5})\b")


LOSSLESS = {"FLAC", "ALAC", "APE", "WAV", "WavPack", "AIFF", "TTA"}


def quality(items):
    """(2, bit depth x sample rate) for lossless, (1, bitrate) for lossy:
    the worst track counts."""
    if not items:
        return (0, 0)
    if all(i.format in LOSSLESS for i in items):
        return (2, min((i.bitdepth or 16) * (i.samplerate or 44100) for i in items))
    return (1, min(i.bitrate or 0 for i in items if i.format not in LOSSLESS))


def better(a, b):
    """Clearly better: lossless over lossy, more bits or a higher rate, or a
    lossy bitrate at least a quarter higher (VBR averages wobble)."""
    if a[0] != b[0]:
        return a[0] > b[0]
    return a[1] > b[1] if a[0] == 2 else a[1] >= 1.25 * b[1]


def describe(q):
    if q[0] == 2:
        return f"lossless {q[1] / 1000:.0f}k"
    return f"lossy {q[1] // 1000} kbit/s" if q[0] == 1 else "?"


def _where(album):
    item = album.items().get()
    return os.path.dirname(os.fsdecode(item.path)) if item else ""


def folder_hints(name):
    """{label, catalognum, country, year, media} from a folder name's
    bracketed parts. Only what the name states; nothing guessed from the
    title itself."""
    hints = {}
    for group in re.findall(r"[(\[]([^)\]]+)[)\]]", name):
        for part in re.split(r"[.,;]\s+|\s+-\s+|[.,;]$", group):
            part = part.strip()
            if not part:
                continue
            low = part.lower()
            years = YEAR.findall(part)
            if re.search(r"remaster(ed)?|reissue|re-?release|reloaded", low):
                if years:
                    hints["year"] = int(years[-1])
                continue
            long_words = [w for w in re.findall(r"[^\W\d_]+", part) if len(w) >= 4]
            if (
                CATNO.match(part)
                and sum(c.isdigit() for c in part) >= 3
                and not years
                and sum(c.isalpha() for c in part) <= 8
                and not long_words
                and not QUALITY.search(part)
                and not NOT_LABEL.search(part)
            ):
                hints["catalognum"] = part
                continue
            here, rest = {}, []
            m = CAT_TOKEN.search(part)
            if m and not YEAR.search(m.group(1)) and not QUALITY.search(m.group(1)):
                here["catalognum"] = m.group(1)
                part = (part[: m.start()] + part[m.end() :]).strip()
                low = part.lower()
            words = re.sub(r"[^\w\s'-]", " ", low).split()
            for w in words:
                if w in COUNTRY:
                    here["country"] = COUNTRY[w]
                elif w in MEDIA:
                    here["media"] = MEDIA[w]
                elif not YEAR.fullmatch(w):
                    rest.append(w)
            if "hong" in words and "kong" in words:
                here["country"] = "HK"
            label = " ".join(x for x in part.split() if x.lower() in rest)
            if rest and LABEL_WORDS.search(label) and not NOT_LABEL.search(label):
                here["label"] = label.strip(" -")
            # a year counts on its own "(1997)", or beside a label or country
            # "(Universal Russia 2002)"; not inside "Live at ... 2002"
            if years and (not rest or here.get("label") or here.get("country")):
                here["year"] = int(years[-1])
            for k, v in here.items():
                hints.setdefault(k, v)
    return hints


class Pressings(BeetsPlugin):
    def __init__(self):
        super().__init__()
        self.config.add({"margin": 0.02, "doubles": True})
        self.register_listener("import_task_start", self.hints)
        self.register_listener("import_task_before_choice", self.before_choice)
        self.register_listener("import_task_choice", self.chosen)
        # releases taken in each import session so far, {id(session): {mbid: [items]}}:
        # two folders of one release in one run are not in the library yet
        # when the second is matched
        self._taken = {}

    def hints(self, session, task):
        items = getattr(task, "items", None) or []
        paths = [os.fsdecode(p) for p in (getattr(task, "paths", None) or [])]
        if not items or not paths:
            return
        names = []
        for p in paths:
            names.append(os.path.basename(p))
            if DISC_DIR.match(os.path.basename(p)):
                names.append(os.path.basename(os.path.dirname(p)))
        h = {}
        for n in names:
            for k, v in folder_hints(n).items():
                h.setdefault(k, v)
        if not h:
            return
        applied = {}
        for k, v in h.items():
            if all(not i.get(k) for i in items):  # what the files say wins
                for i in items:
                    i[k] = v  # in memory: never stored or written unless the album is imported as-is
                applied[k] = v
        if applied:
            task._pressing_hints = applied
            self._log.info("hints from the folder name: {}", applied)

    @staticmethod
    def _agrees(info, hints):
        def alnum(x):
            return re.sub(r"[^0-9A-Z]", "", str(x).upper())

        def words(x):
            return set(re.findall(r"\w+", str(x).lower())) - {"records", "gmbh", "ltd", "inc", "music", "the"}

        for k, v in hints.items():
            have = getattr(info, k, None) if k != "year" else (info.year, info.original_year)
            if not have or have == (None, None):
                continue
            if k == "catalognum":
                a, b = alnum(v), alnum(have)
                if not (a == b or a.endswith(b) or b.endswith(a)):  # "RR 168 618 217-2" ~ "168 618 217-2"
                    return False
            elif k == "label":
                a, b = words(v), words(have)
                if not a or not b or not (a <= b or b <= a):  # "Universal" ~ "Universal Music Russia"
                    return False
            elif k == "year":
                if v not in have:
                    return False
            elif str(v).lower() != str(have).lower():
                return False
        return True

    def before_choice(self, session, task):
        self.guard(session, task)
        if self.config["doubles"].get(bool):
            self.double(session, task)
        return None

    def double(self, session, task):
        cands = list(getattr(task, "candidates", None) or [])
        if not cands or getattr(task, "rec", None) != Recommendation.strong:
            return
        mbid = cands[0].info.album_id
        if not mbid:
            return
        # a reimport (`import -L`) matches its own album: not a double. beets
        # clears the ids of the items it reads from the library, so the album
        # is known by its files
        items = list(getattr(task, "items", None) or [])
        own = {i.path for i in items}
        have = [(a.id, _where(a), list(a.items())) for a in session.lib.albums(MatchQuery("mb_albumid", mbid))]
        have = [h for h in have if not own.intersection(i.path for i in h[2])]
        have += [(None, "earlier in this import", its) for its in self._taken.get(id(session), {}).get(mbid, [])]
        if not have:
            return
        # a better copy (MP3 -> FLAC, 16 -> 24 bit, 128 -> 320 kbit/s) with
        # every track comes in, and the worse one becomes a double to clear
        # out ("upgrade"); the same or worse is refused
        mine = quality(items)
        upgrade = all(better(mine, quality(its)) and len(items) >= len(its) for _, _, its in have)
        what = "; ".join(f"album {i} {w}" if i else w for i, w, _ in have)
        verdict = "upgrade" if upgrade else "refused"
        if upgrade:
            self._log.info(
                "better copy of a release in the library, taken: {} {} ({} over {})",
                mbid,
                cands[0].info.album,
                describe(mine),
                what,
            )
        else:
            task.rec = Recommendation.medium
            self._log.warning(
                "already in the library, not taken again: {} {} - {} ({}; this copy {})",
                mbid,
                cands[0].info.artist,
                cands[0].info.album,
                what,
                describe(mine),
            )
        out = os.environ.get("BEETS_DOUBLES")
        if out:
            with open(out, "a", encoding="utf-8", newline="") as fh:
                csv.writer(fh, delimiter="\t").writerow(
                    [
                        datetime.now(UTC).isoformat(timespec="seconds"),
                        "; ".join(os.fsdecode(p) for p in task.paths),
                        mbid,
                        f"{cands[0].info.artist} - {cands[0].info.album}",
                        ",".join(str(i) for i, _, _ in have if i),
                        what,
                        verdict,
                        describe(mine),
                    ]
                )

    def chosen(self, session, task):
        match = getattr(task, "match", None)
        if match is not None and getattr(match, "info", None) is not None and match.info.album_id and task.apply:
            self._taken.setdefault(id(session), {}).setdefault(match.info.album_id, []).append(
                list(getattr(task, "items", None) or [])
            )

    def guard(self, session, task):
        cands = list(getattr(task, "candidates", None) or [])
        if len(cands) < 2 or getattr(task, "rec", None) != Recommendation.strong:
            return None
        best = cands[0]
        margin = self.config["margin"].as_number()
        rivals = [
            c
            for c in cands[1:]
            if c.distance.distance - best.distance.distance < margin
            and c.info.releasegroup_id
            and c.info.releasegroup_id == best.info.releasegroup_id
            and c.info.album_id != best.info.album_id
        ]
        if not rivals:
            return None
        # The folder name may settle it: among the near-tied releases, the
        # one that agrees with every hint (each field it has a value for).
        hints = getattr(task, "_pressing_hints", {})
        if hints:
            agree = [c for c in [best] + rivals if self._agrees(c.info, hints)]
            if len(agree) == 1:
                chosen = agree[0]
                if chosen is not best:
                    cands.remove(chosen)
                    task.candidates = [chosen] + cands
                self._log.info("pressing from the folder name {}: {}", hints, chosen.info.album_id)
                return None
        task.rec = Recommendation.medium

        def desc(c):
            return (
                f"{c.info.album_id} {c.info.label or '-'} {c.info.catalognum or '-'} "
                f"{c.info.country or '-'} {c.info.year or '-'} d={c.distance.distance:.3f}"
            )

        self._log.warning("ambiguous pressing, not taken: {} vs {}", desc(best), "; ".join(desc(c) for c in rivals))
        out = os.environ.get("BEETS_AMBIGUOUS")
        if out:
            with open(out, "a", encoding="utf-8", newline="") as fh:
                csv.writer(fh, delimiter="\t").writerow(
                    [
                        datetime.now(UTC).isoformat(timespec="seconds"),
                        "; ".join(os.fsdecode(p) for p in task.paths),
                        str(getattr(task, "_pressing_hints", {})),
                        desc(best),
                    ]
                    + [desc(c) for c in rivals]
                )
        return None
