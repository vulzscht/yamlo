"""What can be done with a whole-disc album once it is in the library, from
its page: another release (task kind `whole-rematch`), and back to the inbox
(`whole-undo`). Its delete is `file.REMOVE`; a person runs it. And for all of
them at once, `whole-cues`: cues of before they said their release, or their
volume levelling."""

import os

from .. import tasks
from . import file as filing
from . import loud, parts, review, store

REMATCH, UNDO, CUES = "whole-rematch", "whole-undo", "whole-cues"


def shaped(a: dict, release: dict) -> dict | str:
    """The release as the discs need it: Discogs has no media, so its tracks
    are laid over the discs by their counts. Or why that cannot be."""
    rid = str(release.get("id") or "")
    if not rid.startswith("discogs:"):
        return release
    return review.release_of(release["info"], parts.Release(a["folder"], filing.parts_of(a)), rid)


def refusal(conn, a: dict, release: dict | str) -> str:
    """Why the album cannot go onto that release, or ""."""
    if isinstance(release, str):
        return release
    places = filing.places_for(a, release)
    if isinstance(places, str):
        return places
    lost = [p for p in store.files(a) if not os.path.isfile(p)]
    if lost:
        return f"{len(lost)} files of the album are not there, e.g. {lost[0]}"
    other = [x for x in store.by_release(conn, release["id"]) if x["id"] != a["id"]]
    return f"the library has that release already: album {store.public(other[0]['id'])}" if other else ""


def _album(run: tasks.Run) -> dict:
    """The album, after what a killed run of the task had begun with it."""
    aid = int(run.args["album"])
    a = store.any_state(run.conn, aid)
    if a is not None:
        filing.finish(run.conn, run.settings, filing._log_of(run.settings, a))
        a = store.any_state(run.conn, aid)
    if a is None or a["state"] not in (store.THERE, "undone"):
        raise tasks.Stopped(f"no whole-disc album {run.args['album']}")
    return a


def step_rematch(run: tasks.Run) -> dict:
    from .. import navidrome, rematch
    from ..net import NetError

    a = _album(run)
    if a["state"] != store.THERE:
        raise tasks.Stopped("the album was taken back to the inbox")
    try:
        release = shaped(a, rematch.fetch_release(run.settings, str(run.args["release"])))
    except NetError as e:
        raise tasks.Stopped(f"release {run.args['release']}: {e}") from None
    why = refusal(run.conn, a, release)
    if why:
        raise tasks.Stopped(why)
    try:
        out = filing.rematch(run.conn, run.settings, int(run.args["album"]), release, run.task["who"], run.id)
    except filing.Refused as e:
        raise tasks.Stopped(str(e)) from None
    navidrome.request_scan(run.conn, run.settings, who=run.task["who"])
    if out["problems"]:
        raise tasks.Stopped("re-matched, but: " + "; ".join(out["problems"])[:600])
    return out


def _card(conn, pl, a: dict) -> str | None:
    """The review card the album was imported from, if it had one."""
    from .. import picks

    for r in conn.execute("SELECT id, folder, status FROM albums WHERE artist_folder = ? ORDER BY id",
                          (a["artist_folder"],)):  # fmt: skip
        if r["status"] in picks.IMPORTED and picks.source_root(pl, r["folder"])[0] == a["source"]:
            return r["id"]
    return None


def step_undo(run: tasks.Run) -> dict:
    """The discs back in the inbox, with a card to pick again."""
    from .. import cards, navidrome, picks

    a = _album(run)
    pl = filing._log_of(run.settings, a)
    card = _card(run.conn, pl, a)
    try:
        if card:
            out = picks.undo(run.conn, run.settings, card, run.task["who"], holder=picks._holder(run), task_id=run.id)
        else:
            out = {"album": a["folder"]}
            if a["state"] == store.THERE:
                out = filing.take_out(run.conn, run.settings, int(run.args["album"]), run.task["who"], run.id)
            out["cards"] = cards.make(run.conn, run.settings, a["artist_folder"], run.task["who"])["cards"]
    except (filing.Refused, picks.UndoRefused, KeyError, ValueError) as e:
        raise tasks.Stopped(f"undo refused: {e}") from None
    navidrome.request_scan(run.conn, run.settings, who=run.task["who"])
    return {k: v for k, v in out.items() if k != "moves"}


def step_cues(run: tasks.Run) -> dict:
    """Every album's cues, with its release and its levelling in them, measured
    where it was not yet; loose tracks beside them get the same. Again it does
    nothing; stopped, it goes on where it was."""
    from .. import navidrome, picks

    out = {"albums": 0, "cues": 0, "measured": 0, "problems": []}
    cut = False
    for a in store.all_there(run.conn):
        if cut := run.stopping():
            break
        if not loud.levelled(a):
            files = [[os.path.join(a["folder"], n) for n in ([d["file"]] if d["image"] else
                      [t["file"] for t in d["tracks"]])] for d in a["discs"]]  # fmt: skip
            try:
                if not loud.level(a, files, run.settings.workers, run.stopping):
                    cut = True
                    break
                store.save_levels(run.conn, a)
                out["measured"] += 1
            except (loud.Unread, OSError) as e:
                out["problems"].append(f"{a['folder']}: not levelled: {e}")
        if not filing.old_cues(a):
            continue
        count = len({d["disc"] for d in a["discs"]})
        tags = [(os.path.join(a["folder"], t["file"]), filing.loose_tags(a, d, t, count))
                for d in a["discs"] if not d["image"] for t in d["tracks"]]  # fmt: skip
        refused = picks.write_all(filing._log_of(run.settings, a), run.id, tags) if tags else None
        if refused:
            out["problems"].append(f"{a['folder']}: {refused[1]}")
            continue
        out["cues"] += filing.renew_cues(a)
        out["albums"] += 1
        out["problems"] += [f"{a['folder']}: {p}" for p in filing.verify(a, audio=False)]
    if out["cues"]:
        navidrome.request_scan(run.conn, run.settings, who=run.task["who"])
    if cut:
        raise tasks.Interrupted
    return out


tasks.kind(CUES, [("cues", step_cues)], setup=review._setup, teardown=review._teardown)
tasks.kind(REMATCH, [("rematch", step_rematch)], setup=review._setup, teardown=review._teardown)
tasks.kind(UNDO, [("undo", step_undo)], setup=review._setup, teardown=review._teardown)


def queue(conn, kind: str, album_id: int, who: str = "", **args) -> int:
    return tasks.enqueue(conn, kind, {"album": int(album_id), **args}, who=who)
