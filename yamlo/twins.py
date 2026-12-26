"""FLAC over ALAC.

Every ALAC in a folder that holds a FLAC goes, whatever its audio: damaged,
unreadable or not, hard-linked or not (another name keeps a hard link's
data). The one exception: where a FLAC in that folder fails `flac -t` (an
ID3 tag in front does not count), the folder rule does not apply there,
since its ALACs may be the only clean copy. Anywhere in the album,
including such a folder, an ALAC goes when its decoded audio equals a sound
FLAC's; the twin of a damaged FLAC therefore stays. An .m4a that reads as
another codec (AAC) always stays. ALAC is never converted.

Every deletion is a row in the log, so nothing goes unrecorded; with
`apply=False` nothing is deleted and the rows say what would be.
"""

import csv
import os
from datetime import UTC, datetime

from .audio import flac_sound, m4a_codec, pcm_md5


def find(folder: str) -> tuple[list[str], list[str]]:
    flacs, alacs = [], []
    for dp, dns, fns in os.walk(folder):
        dns[:] = sorted(d for d in dns if not d.startswith((".", "@")))
        for f in sorted(fns):
            if f.startswith("."):
                continue
            p = os.path.join(dp, f)
            if f.lower().endswith(".flac"):
                flacs.append(p)
            elif f.lower().endswith((".m4a", ".alac", ".mp4")):
                alacs.append(p)
    return flacs, alacs


def remove_alac_twins(folder: str, log_path: str, tree: bool = True, apply: bool = True,
                      drop=None) -> list[tuple[str, str]]:  # fmt: skip
    """The ALACs that go (deleted when `apply`), as (path, why). tree=False:
    the same-folder rule only, without decoding. drop(path, why): what is
    done with one instead of deleting it (spares.py), and the word for it in
    the log; "" when it stays after all."""
    flacs, alacs = find(folder)
    if not flacs or not alacs:
        return []
    alac_dirs = {os.path.dirname(a) for a in alacs}
    flac_dirs = set()
    for d in {os.path.dirname(f) for f in flacs} & alac_dirs:
        if all(flac_sound(f) for f in flacs if os.path.dirname(f) == d):
            flac_dirs.add(d)
    # beside a sound FLAC an unreadable .m4a goes too (no moov); one that
    # reads as another codec (AAC) stays
    alacs = [a for a in alacs if m4a_codec(a) in (("alac", "") if os.path.dirname(a) in flac_dirs else ("alac",))]
    have = None
    gone: list[tuple[str, str]] = []
    with open(log_path, "a", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, delimiter="\t")
        for a in alacs:
            if os.path.dirname(a) in flac_dirs:
                why, h = "FLAC in the same folder", ""
            else:
                if not tree:
                    continue
                if have is None:
                    have = {x for x in (pcm_md5(f) for f in flacs) if x}
                h = pcm_md5(a)
                if not (h and h in have):
                    continue
                why = "identical audio to a FLAC in the album"
            word = "deleted" if apply else "would delete"
            if drop is not None:
                word = drop(a, why)
                if not word:
                    continue
            elif apply:
                os.remove(a)
            w.writerow([datetime.now(UTC).isoformat(timespec="seconds"), word, a, why, h])
            gone.append((a, why))
    return gone
