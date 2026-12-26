"""Whole-disc releases on the Review page: the import a person's pick asks
for, and the cut.

A pick of any kind (a release, Discogs, Bandcamp, details by hand) files the
discs uncut, as the artist's import does (`file.put`). The person has decided
which release it is, so one whose listed lengths are off is taken too, as
long as its discs have as many tracks; the result says so.

A disc that a music server cannot play from one file is not taken. The card
offers the cut instead (task kind `cut`): the discs of that one folder are
split into tracks, in their own codec, the originals set aside under
<work dir>/<artist>/normalise/originals/, and the card is then imported track
by track. Nothing else in yamlo cuts a disc.
"""

import json
import os

from .. import library_files as lf
from .. import links, review, tasks
from ..normalise import apply as norm_apply
from ..normalise.plan import plan as norm_plan
from . import file as filing
from . import parts, store

CUT = "cut"


def release_of(info: dict, rel: parts.Release, rid: str) -> dict | str:
    """Details without media (a page's or a person's track list, in order) as
    a release: one medium for each disc file, by their track counts."""
    tracks = info.get("tracks") or []
    if len(tracks) != rel.tracks:
        return f"the release lists {len(tracks)} tracks, the discs have {rel.tracks}"
    who, media, at = info.get("artist") or "", [], 0
    for i, p in enumerate(rel.parts, 1):
        mine = tracks[at : at + len(p.seconds)]
        at += len(p.seconds)
        media.append({"position": i, "format": info.get("media") or "", "tracks": [
            {"position": n, "title": t.get("title") or "",
             "length": int(float(t["seconds"]) * 1000) if t.get("seconds") else None,
             **({"artist-credit": [{"name": t["artist"]}]} if t.get("artist") else {})}
            for n, t in enumerate(mine, 1)]})  # fmt: skip
    return {"id": rid, "title": info.get("album") or "", "date": str(info.get("date") or ""),
            "artist-credit": [{"name": who or "Various Artists"}], "country": info.get("country") or "",
            "info": info, "media": media}  # fmt: skip


def _picked(ctx, rel: parts.Release, kind: str, value: str) -> dict | str:
    from .. import picks, rematch

    if kind == "release":
        return picks.mb_release(ctx.net(), value)
    if kind == "discogs":
        got = rematch.discogs_release(ctx.settings, f"discogs:{value}")
        return release_of(got["info"], rel, got["id"])
    if kind == "bandcamp":
        return release_of(picks.bandcamp_info(picks.fetch_text(ctx, value), value), rel, "")
    return release_of(picks.manual_info(value, ctx.settings)[0], rel, "")


def whole_import(ctx, pl, rel: parts.Release, kind: str, value: str) -> tuple[str, int, str]:
    """(status, files, detail), as the importers of `picks` give."""
    from .. import picks
    from ..net import NetError

    if rel.why:
        return "not-taken", 0, f"{rel.why[0]}. Cut it into tracks to import it."
    try:
        release = _picked(ctx, rel, kind, value)
    except (NetError, OSError, ValueError) as e:
        return "failed", 0, f"{kind} {value if kind != 'manual' else 'details'}: {e or type(e).__name__}"
    if isinstance(release, str):
        return "not-taken", 0, release
    if release["id"] and not ctx.keep_double:
        have = [a["folder"] for a in store.by_release(ctx.conn, release["id"])]
        if kind == "release":
            have += [a["dir"] for a in picks.in_library(ctx.beets, value, [])]
        if have:
            return "double", 0, f"already in the library: {'; '.join(have)}"
    note = ""
    places = parts.lay(rel.parts, release, whole=False)
    if isinstance(places, str):
        why, places = places, parts.lay(rel.parts, release, lengths=False, whole=False)
        if isinstance(places, str):
            return "not-taken", 0, f"the discs against the release: {why}"
        note = "; the release's listed lengths are off"
    try:
        aid = filing.put(ctx.conn, ctx.settings, pl, rel, places, release, f"task:{ctx.task_id}", ctx.net())
    except filing.Refused as e:
        return "not-taken", 0, str(e)
    a = store.get(ctx.conn, aid)
    n, wrong = len(store.files(a)), filing.verify(a)
    if wrong:
        return "problems", n, "; ".join(wrong)[:600]
    return "imported", n, f"{len(rel.images)} discs in the library, uncut, {rel.tracks} tracks{note}"


# --- the cut ------------------------------------------------------------------------------------


def step_cut(run: tasks.Run) -> dict:
    from .. import cards, db, picks

    conn, s = run.conn, run.settings
    try:
        card = picks.card(conn, str(run.args["album"]))
        pl = picks.place(s, card)
    except (KeyError, ValueError) as e:
        raise tasks.Stopped(str(e)) from None
    folder = card["folder"]
    if card["status"] in picks.DONE or not os.path.isdir(folder) or parts.read(folder) is None:
        raise tasks.Stopped("nothing to cut: no disc in one file waits there")
    out = os.path.join(pl.out, "normalise")
    # a link into the downloads is read, never written: the cut may take it
    ours = links.shared(str(s.downloads_dir)) if s.downloads_dir and os.path.isdir(s.downloads_dir) else frozenset()
    every = norm_plan([folder], out, str(s.music_root), ours)
    ops = [o for o in every if o["op"] != "skip"]
    images = [os.path.join(o["dir"], o["src"]) for o in ops if o["op"] == "split"]
    if not images:
        why = next((f"{o['src']}: {o['why']}" for o in every if o["op"] == "skip"), "no cue fits them")
        raise tasks.Stopped(f"the discs cannot be cut: {why}")
    need = 2 * sum(os.path.getsize(p) for p in images)
    st = os.statvfs(folder)
    if st.f_bavail * st.f_frsize - need < s.min_free_bytes:
        raise tasks.Stopped("not enough free space to cut it")
    for p in lf.walk([folder]):
        if p not in images and os.stat(p).st_nlink > 1:
            links.own_copy(p)
    ctx = norm_apply.Ctx(out, str(s.music_root), os.path.join(str(s.scratch_dir), f"yamlo-cut-{run.id}"))
    norm_apply.apply(ops, ctx, workers=s.workers)
    bad = [r for r, problems in norm_apply.verify(ctx, follow=[pl.moves, pl.parked])
           if problems and picks.under(r[2], folder)]  # fmt: skip
    left = [p for p in images if os.path.exists(p)]
    if bad or left:
        raise tasks.Stopped(f"the cut failed for {len(bad) or len(left)} discs (normalise/done.tsv); the discs"
                            " are kept")  # fmt: skip
    # the tracks' hashes under the paths the card's folder had before it was parked
    chain, parked = picks.gathers(pl), picks.read_tsv(pl.parked)
    lf.manifest(list(lf.walk([folder])), pl.manifest, s.workers,
                name=lambda p: picks.original(picks.ungather(p, chain), parked))  # fmt: skip
    facts = cards.facts(folder)
    old = json.loads(conn.execute("SELECT facts FROM albums WHERE id = ?", (card["id"],)).fetchone()["facts"] or "{}")
    facts.update({k: old[k] for k in ("found",) if k in old})
    conn.execute("UPDATE albums SET facts = ?, version = version + 1, updated = ? WHERE id = ?",
                 (json.dumps(facts, ensure_ascii=False), db.now(), card["id"]))  # fmt: skip
    review.refresh(conn, card["id"])
    tasks.event(conn, "discs cut", run.task["who"], run.id, album=card["id"], discs=len(images))
    return {"discs": len(images), "tracks": facts["files"]}


def queue_cut(conn, album: str, who: str = "") -> int:
    return tasks.enqueue(conn, CUT, {"album": album}, who=who)


def _setup(run: tasks.Run, first: str) -> None:
    from ..picks import _setup_card

    _setup_card(run, first)


def _teardown(run: tasks.Run, outcome: str, step: str, note: str) -> None:
    from ..picks import teardown

    teardown(run, outcome, step, note)


tasks.kind(CUT, [("cut", step_cut)], setup=_setup, teardown=_teardown)
