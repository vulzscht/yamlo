"""Text folding for matching names and titles across spellings: case, ё/е,
punctuation, Cyrillic against its Latin romanisations, and the edition
notes rips put around an album's title."""

import difflib
import re
import unicodedata

# Cyrillic letters to Latin, one common romanisation; the variants of the
# others are folded onto it by ROMAN_FOLD
CYR = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюяіїєґ",
               ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "i", "k", "l", "m", "n", "o", "p", "r", "s",
                "t", "u", "f", "h", "ts", "ch", "sh", "sch", "", "y", "", "e", "yu", "ya", "i", "i", "e", "g"],
               strict=True))  # fmt: skip
ROMAN_FOLD = [("shch", "sch"), ("tch", "ch"), ("yo", "e"), ("jo", "e"), ("ye", "e"), ("je", "e"),
              ("ja", "ya"), ("ju", "yu"), ("kh", "h"), ("iy ", "y "), ("ij ", "y "), ("w", "v"), ("x", "ks"),
              ("ph", "f")]  # fmt: skip
# words in brackets that describe an edition or a rip, not the album
EDITION_WORDS = re.compile(
    r"издани|переиздан|edition|remaster|reissue|re-issue|deluxe|limited|bonus|expanded|anniversary|"
    r"lossless|flac|mp3|ape|wav|alac|m4a|kbps|vinyl|lp\b|digipak|japan|\bjp\b|\bjpn\b|web|\bcd\b|cdm|"
    r"\bdisc\b|\bdisk\b|диск|сборник|compilation|promo|single|\bep\b|hdcd|sacd|mfsl|24bit|24-bit|16bit|"
    r"rip|eac|scan|скан|label|records|catalog|cat\.|tracks?\b",
    re.I,
)
YEAR = re.compile(r"(?<!\d)(19[3-9]\d|20[0-3]\d)(?!\d)")


def norm(s: str | None) -> str:
    """Lower case, NFKC, ё as е, & as "and", punctuation as single spaces."""
    s = unicodedata.normalize("NFKC", s or "").lower().replace("ё", "е").replace("&", " and ")
    s = re.sub(r"[\W_]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def latin(s: str) -> str:
    """Cyrillic to Latin, then the usual romanisation variants folded alike,
    so that "Yeshchyo raz" and "Ещё раз" come out the same. Expects `norm`ed
    text."""
    t = "".join(CYR.get(c, c) for c in s) + " "
    for a, b in ROMAN_FOLD:
        t = t.replace(a, b)
    return t.strip()


def sim(a: str | None, b: str | None) -> float:
    """Title similarity, 0..1: the better of the folded strings as they are
    and both transliterated to Latin."""
    a, b = norm(a), norm(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    r1 = difflib.SequenceMatcher(None, a, b).ratio()
    la, lb = latin(a), latin(b)
    r2 = 1.0 if la == lb else difflib.SequenceMatcher(None, la, lb).ratio()
    return max(r1, r2)


def split_title(raw: str | None) -> tuple[str, int | None, int | None, list[str]]:
    """A folder or album name taken apart: (title, the album's year, the
    edition's year, the bracketed notes).

    "[1990] Title (Reissue 2005)" -> ("Title", 1990, 2005, ["Reissue 2005"]);
    "Title - 1990" -> ("Title", 1990, None, []); a trailing "CD 2" goes too.
    """
    s = raw or ""
    original = edition = None
    m = re.match(r"^\s*[\[(]?\s*(19[3-9]\d|20[0-3]\d)\s*[\])]?\s*[-–—.,_ ]+\s*", s)
    if m:
        original = int(m.group(1))
        s = s[m.end() :]
    noise = []
    for b in re.findall(r"[\[(\{]([^\])\}]*)[\])\}]", s):
        ys = [int(y) for y in YEAR.findall(b)]
        if EDITION_WORDS.search(b) or (ys and original):
            noise.append(b)
            if ys and not edition:
                edition = ys[-1]
        elif ys and not original and len(b.strip()) <= 6:
            original = ys[0]
            noise.append(b)
        else:
            noise.append(b)
    core = re.sub(r"[\[(\{][^\])\}]*[\])\}]", " ", s)
    m = re.search(r"\s[-–—]\s*(19[3-9]\d|20[0-3]\d)\s*$", core)
    if m and not original:
        original = int(m.group(1))
        core = core[: m.start()]
    core = re.sub(r"[\s,._-]+(cd|disc|disk|диск)\s*[-_.]?\s*\d+\s*$", "", core, flags=re.I)
    core = re.sub(r"\s+", " ", core).strip(" -–—._")
    return core, original, edition, noise


def year_of(date) -> int | None:
    """The first plausible year in a date or text, or None."""
    m = YEAR.search(str(date or ""))
    return int(m.group(1)) if m else None


def alnum(s: str | None) -> str:
    """Upper-case letters and digits only: catalogue numbers and barcodes
    compared without their punctuation."""
    return re.sub(r"[^A-Z0-9]", "", (s or "").upper())
