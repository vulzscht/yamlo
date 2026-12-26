"""Copies of one album among the releases of the downloads: which releases
hold the same album, how they differ, and which one to take.

Two discs are copies when they share most of their tracks by title and
length, or, where the titles are written otherwise, have as many tracks of
the same lengths in the same order. A disc is a disc image, or the tracks of
one folder, so an album inside a box set is found too. Lengths may differ by
a twentieth here: pressings cut the pauses differently. A concert with the
same songs differs more than that.

Of the copies one is taken: lossless before lossy, a CD before a vinyl rip,
whole tracks before shortened ones, then the one with the most dynamic range,
and among equals the one with more tracks, then the one that brings the least
else along. An album the library has needs none. A release with a disc image
the import cannot split (`unsplit`) is never taken: it would stop the import.

A box that holds several albums which others have one by one stands for none
of them: beside it, or with it in the library, each album still comes in on
its own (`boxes`)."""

import difflib
import hashlib
import json
import os
import re
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from itertools import combinations

from . import db, sound, tasks

NEAR = 4.0  # seconds
LOOSE = 0.05  # and this share of the length, between copies of one album
MOST = 0.7  # of the shorter disc's tracks are shared by copies
HALF = 0.45  # of the longer disc's tracks, at least, the shorter one has
TUNES = 5  # tracks measured of an album
LONGEST = 600  # seconds of one
ALIKE = 0.5  # dB of range that decide nothing between copies
BETTER = 1.0  # dB more are worth a second copy, where one comes in anyway
SHORT = 0.985  # of the usual length: less is a shortened copy
VINYL = re.compile(r"vinyl|(?<!mini)(?<!mini[ -])\b(?:\d+x?)?lp\b", re.I)


def discs(releases: list[dict]) -> list[dict]:
    """The discs of the releases: a disc image, or a folder's loose tracks."""
    out = []
    for n, r in enumerate(releases):
        by_file, loose = defaultdict(list), defaultdict(list)
        for i, t in enumerate(r["tracks"]):
            by_file[t["file"]["path"]].append(i)
        for path, idx in by_file.items():
            if len(idx) > 1:
                out.append({"release": n, "tracks": idx, "image": True})
            else:
                loose[os.path.dirname(path)] += idx
        out += [{"release": n, "tracks": idx, "image": False} for idx in loose.values()]
    for d in out:
        d["list"] = [releases[d["release"]]["tracks"][i] for i in d["tracks"]]
        d["keys"] = {t["key"] for t in d["list"]} - {""}
    return out


def _close(a: float, b: float) -> bool:
    return abs(a - b) <= max(NEAR, LOOSE * max(a, b))


def _alike(a: str, b: str) -> bool:
    """One title written in two ways: with the guests, or with a slip."""
    if min(len(a), len(b)) < 4:
        return a == b
    return a in b or b in a or difflib.SequenceMatcher(None, a, b, autojunk=False).ratio() >= 0.8


def align(a: list[dict], b: list[dict], alike: bool = True) -> list[tuple[int, int]]:
    """The tracks two discs share, by title and length."""
    out, used = [], set()
    for same in (str.__eq__, _alike) if alike else (str.__eq__,):
        done = {i for i, _ in out}
        for i, t in enumerate(a):
            if i in done or not t["key"]:
                continue
            for j, u in enumerate(b):
                if j not in used and u["key"] and _close(t["seconds"], u["seconds"]) and same(t["key"], u["key"]):
                    out.append((i, j))
                    used.add(j)
                    break
    return sorted(out)


def in_order(a: list[dict], b: list[dict]) -> bool:
    """As many tracks, of the same lengths, one after the other."""
    near = sum(abs(t["seconds"] - u["seconds"]) <= 3 for t, u in zip(a, b, strict=False))
    return len(a) == len(b) >= 3 and near >= 0.85 * len(a)


def _run(a: list[dict], b: list[dict]) -> int:
    """How many of the tracks have the same lengths in the same order."""
    n = at = 0
    for t in a:
        j = next((j for j in range(at, len(b)) if abs(t["seconds"] - b[j]["seconds"]) <= 1.5), None)
        if j is not None:
            n, at = n + 1, j + 1
    return n


def shared(x: dict, y: dict) -> list[tuple[int, int]]:
    """The tracks two copies of an album have in common; none when they are
    not copies of one."""
    a, b = x["list"], y["list"]
    few, many = sorted((len(a), len(b)))
    if few < HALF * many or (few < 3 and few != many):
        return []
    if in_order(a, b):
        return [(i, i) for i in range(len(a)) if abs(a[i]["seconds"] - b[i]["seconds"]) <= 3]
    if len(x["keys"] & y["keys"]) < 0.4 * few and _run(a, b) < MOST * few:
        return []  # before the titles are compared letter by letter
    pairs = align(a, b)
    return pairs if len(pairs) >= (MOST if few > 2 else 1) * few else []


def also_there(mine: list[dict], theirs: list[dict]) -> dict[tuple[int, int], set[tuple[int, bool]]]:
    """Tracks another copy of the album has under another spelling or a few
    seconds shorter, which title and length alone miss: (release, track) of
    `mine` to the releases of `theirs` and whether losslessly. The title has
    to be alike, or missing: a pressing may have another song in the same
    place."""
    out = defaultdict(set)
    other = [*discs(theirs), *_sets(theirs)]
    for d in [*discs(mine), *_sets(mine)]:
        for e in other:
            pairs = shared(d, e)
            if not pairs:
                continue
            place = [(i, j) for i, j in pairs if i == j and not (d["list"][i]["key"] and e["list"][j]["key"])]
            for i, j in {*align(d["list"], e["list"]), *place}:
                out[d["release"], d["tracks"][i]].add((e["release"], e["list"][j]["file"]["lossless"]))
    return out


def _sets(releases: list[dict]) -> list[dict]:
    """The releases of several discs, each as one list of tracks."""
    several = Counter(d["release"] for d in discs(releases))
    return [{"release": n, "tracks": list(range(len(r["tracks"]))), "list": r["tracks"],
             "keys": {t["key"] for t in r["tracks"]} - {""}}
            for n, r in enumerate(releases) if several[n] > 1]  # fmt: skip


def albums(all_discs: list[dict], releases: list[dict], stopping=lambda: False) -> list[list[int]]:
    """The discs, by number, in groups of copies."""
    up = list(range(len(all_discs)))

    def top(i: int) -> int:
        while up[i] != i:
            i = up[i]
        return i

    met = defaultdict(set)  # two releases: the discs of the first the second has
    for i, a in enumerate(all_discs):
        if stopping():
            raise tasks.Interrupted()
        for j in range(i):
            b = all_discs[j]
            if shared(a, b):
                up[top(i)] = top(j)
                met[a["release"], b["release"]].add(i)
                met[b["release"], a["release"]].add(j)
    # one set, cut into discs differently: the parts belong together
    mine = defaultdict(list)
    for i, d in enumerate(all_discs):
        mine[d["release"]].append(i)
    whole = {d["release"]: d for d in _sets(releases)}
    for a, b in ((a, b) for a in whole for b in whole if a < b):
        apart = len(met[a, b]) < len(mine[a]) or len(met[b, a]) < len(mine[b])
        if apart and shared(whole[a], whole[b]):
            for i in (*mine[a], *mine[b]):
                up[top(i)] = top(mine[a][0])
    out = defaultdict(list)
    for i in range(len(all_discs)):
        out[top(i)].append(i)
    return sorted(out.values())


# --- the sound of the copies -------------------------------------------------------------------


class Cache:
    """What was measured, by the files it was measured on."""

    def __init__(self, conn=None):
        self.conn, self.mine = conn, {}

    def get(self, key: str):
        if self.conn is None:
            return self.mine.get(key)
        r = self.conn.execute("SELECT result FROM sounds WHERE key = ?", (key,)).fetchone()
        return json.loads(r["result"]) if r else None

    def put(self, key: str, result) -> None:
        if self.conn is None:
            self.mine[key] = result
        else:
            self.conn.execute("INSERT OR REPLACE INTO sounds (key, result, updated) VALUES (?, ?, ?)",
                              (key, json.dumps(result), db.now()))  # fmt: skip


def listen(group: list[dict], cache: Cache, workers: int = 4, stopping=lambda: False) -> list[dict]:
    """Each copy's master and range: copies with the same number are the same
    master. None where a copy could not be decoded, or shares no track. The
    range is measured only where there is a choice between masters."""
    pairs = [[align(a["list"], b["list"]) or shared(a, b) for b in group] for a in group]
    ref = max(range(len(group)), key=lambda i: sum(map(len, pairs[i])))
    has = Counter(i for p in pairs[ref] for i, _ in p)
    long = [i for i, t in enumerate(group[ref]["list"]) if t["seconds"] >= 2 * sound.PASSAGE and has[i] > 1]
    most = max((has[i] for i in long), default=0)
    long = [i for i in long if has[i] == most]
    tunes = [long[int((k + 0.5) * len(long) / TUNES)] for k in range(TUNES)] if len(long) > TUNES else long
    plan = []  # for each copy its tracks, None for one it has not
    for d, p in zip(group, pairs[ref], strict=True):
        at = dict(p)
        plan.append([d["list"][at[i]] if i in at else None for i in tunes])
    middle = [min(t["seconds"] for t in same if t) / 2 for same in zip(*plan, strict=True)]
    key = hashlib.sha256(json.dumps([[t and _mark(t) for t in p] for p in plan]).encode()).hexdigest()
    if (known := cache.get(key)) is not None:
        return known

    def each(work, jobs: list) -> list:
        with ThreadPoolExecutor(workers) as ex:
            out = list(ex.map(lambda job: work(*job) if job and not stopping() else None, jobs))
        if stopping():
            raise tasks.Interrupted()
        return out

    jobs = [t and (t["file"]["path"], t["at"] + m) for p in plan for t, m in zip(p, middle, strict=True)]
    found = each(sound.passage, jobs)
    heard = [found[k * len(tunes) : (k + 1) * len(tunes)] for k in range(len(plan))]
    masters, which = [], []  # the first copy of each master; each copy's master
    for k, h in enumerate(heard):
        if all(x is None for x in h):
            which.append(None)
            continue
        n = next((n for n, m in enumerate(masters) if sound.same_master(heard[m], h)), len(masters))
        if n == len(masters):
            masters.append(k)
        which.append(n)
    chosen = masters if len(masters) > 1 else []
    jobs = [t and (t["file"]["path"], t["at"], min(t["seconds"], LONGEST)) for m in chosen for t in plan[m]]
    found = each(sound.dynamic_range, jobs)
    ranges = []
    for n in range(len(masters)):
        some = [x for x in found[n * len(tunes) : (n + 1) * len(tunes)] if x is not None]
        ranges.append(round(sum(some) / len(some), 1) if some else None)
    out = [{"master": n, "range": None if n is None else ranges[n]} for n in which]
    cache.put(key, out)
    return out


def _mark(t: dict) -> list[str]:
    f = t["file"]
    return [str(v) for v in (f["ino"], f["size"], f["md5"], round(t["at"], 3), round(t["seconds"], 3))]


# --- which one to take ----------------------------------------------------------------------------


def _length(group: list[dict]) -> list[float]:
    """Each copy's length against the usual one, over the tracks it shares
    with the copy that shares most."""
    pairs = [[align(a["list"], b["list"]) for b in group] for a in group]
    ref = max(range(len(group)), key=lambda i: sum(map(len, pairs[i])))
    times = defaultdict(list)
    for d, p in zip(group, pairs[ref], strict=True):
        for i, j in p:
            times[i].append(d["list"][j]["seconds"])
    usual = {i: sorted(v)[len(v) // 2] for i, v in times.items()}
    out = []
    for d, p in zip(group, pairs[ref], strict=True):
        want = sum(usual[i] for i, _ in p)
        out.append(sum(d["list"][j]["seconds"] for _, j in p) - want if want else 0.0)
        if want and out[-1] > (SHORT - 1) * want:
            out[-1] = 0.0
    return out


def boxes(groups: list[dict]) -> set:
    """Releases, and folders of the library, that hold two albums or more
    which other releases have one by one. An album with a second disc of its
    own is no box."""
    has = defaultdict(set)  # who: the albums there; a folder is ("shelf", place)
    for n, g in enumerate(groups):
        for d in [] if g["extra"] else g["discs"]:
            has[d["release"]].add(n)
            for p in d["places"]:
                has["shelf", p].add(n)
    out = set()
    for who, mine in has.items():
        parts = {frozenset(x) for w, x in has.items() if not isinstance(w, tuple) and x < mine}
        if any(not a & b for a, b in combinations(parts, 2)):
            out.add(who)
    return out


def compare(releases: list[dict], shelved, here: set[int], cache: Cache, workers: int = 4,
            stopping=lambda: False) -> tuple[list[list[dict]], set[int]]:  # fmt: skip
    """For every release what is to be said of its discs that have copies, and
    the numbers of the releases to take. `shelved(track)`: the folders of the
    library that have it."""
    every = discs(releases)
    groups = []
    for ids in albums(every, releases, stopping):
        group = [every[i] for i in ids]
        several = len({d["release"] for d in group}) > 1
        heard = listen(group, cache, workers, stopping) if several else [{}] * len(group)
        short = _length(group) if several else [0.0]
        for d, h, s in zip(group, heard, short if several else [0.0] * len(group), strict=True):
            files = [t["file"] for t in d["list"]]
            d |= {"range": None, "master": None, **h, "short": round(-s),
                  "lossless": all(f["lossless"] for f in files),
                  "vinyl": bool(VINYL.search(releases[d["release"]]["folder"])),
                  "held": [set(shelved(t)) for t in d["list"]]}  # fmt: skip
            enough = MOST * len(d["list"])
            d["places"] = {p for p, n in Counter(p for h in d["held"] for p in h).items() if n >= enough}
            d["shelf"] = sum(map(bool, d["held"])) >= enough
        groups.append({"discs": group, "shelf": any(d["shelf"] for d in group),
                       "extra": max(len(d["list"]) for d in group) < 3})  # fmt: skip
    boxed = boxes(groups)
    for g in groups:
        places = {("shelf", p) for d in g["discs"] for p in d["places"]}
        g["boxed"] = bool(places) and places <= boxed
    stuck = {i for i, r in enumerate(releases) if r["unsplit"]}
    taken = set(here) - stuck
    able = {i for i, r in enumerate(releases) if not r["unfinished"]} - stuck | taken

    def of(g: dict) -> set[int]:
        return {d["release"] for d in g["discs"]}

    def rank(g: dict, among: set[int]) -> list[dict]:
        """The copies that are as good as any, the best one first."""
        left = [d for d in g["discs"] if d["release"] in among]
        for good in (lambda d: d["lossless"], lambda d: not d["vinyl"], lambda d: not d["short"]):
            left = [d for d in left if good(d)] or left
        top = max((d["range"] or 0 for d in left), default=0)
        left = [d for d in left if d["range"] is None or d["range"] >= top - ALIKE] or left
        size = Counter()
        for d in g["discs"]:
            size[d["release"]] += len(d["list"])
        left.sort(key=lambda d: (-size[d["release"]], d["release"] not in taken,
                                 len(releases[d["release"]]["tracks"]), d["image"], d["release"]))  # fmt: skip
        return left

    alone = able - boxed

    def wanted(g: dict) -> bool:
        return of(g) & alone if g["boxed"] else not g["shelf"] and of(g) & able

    def covered(d: dict, g: dict) -> bool:
        """Whether what comes in, or the library, has this disc's album."""
        n = len(d["list"])
        if g["extra"]:  # loose songs, wherever they are
            have = align(d["list"], [t for i in taken for t in releases[i]["tracks"]], alike=False)
            return all(i in dict(have) or d["held"][i] for i in range(n))
        no = boxed if d["release"] in alone else set()
        if d["shelf"] and (not d["places"] or any(("shelf", p) not in no for p in d["places"])):
            return True
        for e in g["discs"]:
            if e["release"] in taken - no and len(align(d["list"], e["list"])) >= MOST * n:
                return True
        # one concert cut into other discs: half of it in one release
        return any(2 * len(align(d["list"], releases[i]["tracks"], alike=False)) >= n for i in of(g) & taken - no)

    needed = [g for g in groups if not g["extra"] and wanted(g)]
    # first what only one release has: it comes in whatever else is there
    for g in needed:
        if len(of(g) & able) == 1:
            taken |= of(g) & able
    for g in needed:
        among = alone if of(g) & alone else able
        best, mine = rank(g, among), rank(g, taken & among)
        if not mine or _worse(mine[0], best[0]):
            taken.add(best[0]["release"])
    # what none of those has comes in as well: a chain of copies may have joined
    # two albums, and loose songs are no album of their own
    for g in groups:
        first = rank(g, able)
        rest = [d for d in g["discs"] if d["release"] in able and not any(d is e for e in first)]
        rest.sort(key=lambda d: (not d["lossless"], d["vinyl"], bool(d["short"]), -(d["range"] or 0)))
        for d in [] if g["extra"] and g["shelf"] else [*first, *rest]:
            if d["release"] not in taken and not covered(d, g):
                taken.add(d["release"])
    return _said(releases, groups, taken, rank), taken


def _worse(a: dict, b: dict) -> bool:
    """Whether `a`, which comes in anyway, is worth a second copy `b`."""
    if (a["lossless"], not a["vinyl"], not a["short"]) != (b["lossless"], not b["vinyl"], not b["short"]):
        return True
    return a["range"] is not None and b["range"] is not None and b["range"] - a["range"] >= BETTER


def _said(releases: list[dict], groups: list[dict], taken: set[int], rank) -> list[list[dict]]:
    out = [[] for _ in releases]
    for n, g in enumerate(groups):
        ids = {d["release"] for d in g["discs"]}
        best = (rank(g, ids & taken) or rank(g, ids))[0]
        for d in g["discs"]:
            shares = d is not best and (align(d["list"], best["list"]) or shared(d, best))
            both = {i for i, _ in shares or ()}
            out[d["release"]].append({
                "album": n, "copies": len(ids), "tracks": len(d["list"]), "range": d["range"],
                "short": d["short"], "vinyl": d["vinyl"], "shelf": g["shelf"],
                "boxed": g["boxed"],
                "than": best["release"], "than_range": best["range"],
                "same": None if d is best or d["master"] is None or best["master"] is None
                else d["master"] == best["master"],
                "more": [t["title"] for i, t in enumerate(d["list"]) if i not in both] if shares else [],
            })  # fmt: skip
    return out
